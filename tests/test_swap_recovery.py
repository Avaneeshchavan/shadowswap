"""Disposable cutovers with real app sessions and a killable migration worker."""

import json
import select
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from time import monotonic, sleep

import pytest
from psycopg import sql

from shadowswap.backfill import backfill
from shadowswap.db import connect_demo
from shadowswap.guard import migration_guard
from shadowswap.load import prepare_receipts, request
from shadowswap.recovery import abort, resume
from shadowswap.seed import seed_orders
from shadowswap.shadow import create_shadow
from shadowswap.state import load_run
from shadowswap.swap import swap


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 10**9)
    with connect_demo() as conn:
        conn.autocommit = True
        with conn.transaction():
            conn.execute("CREATE SCHEMA swap_test")
            conn.execute("SET search_path TO swap_test")
            seed_orders(conn, 5)
            prepare_receipts(conn)
        try:
            yield conn
        finally:
            conn.execute("DROP SCHEMA swap_test CASCADE")


def setup_run(column="id"):
    with migration_guard("swap_test", "orders") as owner:
        create_shadow(owner, "swap_test", "orders", column)
        run = resume(owner, load_run(owner, "swap_test", "orders"))
        list(backfill(owner, run))
        return load_run(owner, "swap_test", "orders")


def recover(run):
    with migration_guard(run.schema, run.table) as owner:
        saved = load_run(owner, run.schema, run.table, run.run_id)
        return resume(owner, saved)


@pytest.mark.parametrize("table", ["orders", "orders__old"])
def test_resume_accepts_committed_swap_only_with_matching_oids(app, table):
    run = setup_run()
    with migration_guard(run.schema, run.table) as owner:
        swap(owner, run)
    assert recover(run).phase == "swapped"
    app.execute(sql.SQL("ALTER TABLE {} RENAME TO moved").format(sql.Identifier(table)))
    app.execute(sql.SQL("CREATE TABLE {} (LIKE moved)").format(sql.Identifier(table)))
    with pytest.raises(ValueError, match="identity"):
        recover(run)


def test_confirmations_include_the_actual_write_destination(app):
    run = setup_run()
    events = [request(app, "destination", op, action, key)
              for op, (action, key) in enumerate([("insert", None), ("update", 1), ("delete", 2)])]
    assert [e["table_oid"] for e in events] == [run.source_oid] * 3


# Only the test worker pauses. For a lost reply, send COMMIT and never
# consume its result. The parent checks visibility from another connection.
WORKER = """
import sys
from shadowswap import swap
from shadowswap.guard import migration_guard
from shadowswap.state import load_run

stage = sys.argv[1]
rename = swap._rename_table
change = swap.change_phase

def pause():
    print(owner.info.backend_pid, flush=True)
    if sys.stdin.readline().strip() != "continue":
        raise RuntimeError("worker lost its parent")

def rename_table(conn, table, name):
    if name == "orders__old" and stage == "before_rename":
        pause()
    rename(conn, table, name)
    if name == "orders__old" and stage == "between_renames":
        pause()

def finish(conn, run, phase):
    change(conn, run, phase)
    if stage in ("before_commit", "lost_reply", "commit"):
        pause()
    if stage == "lost_reply":
        conn.pgconn.send_query(b"COMMIT")
        conn.pgconn.flush()
        pause()

swap._rename_table = rename_table
swap.change_phase = finish
with migration_guard("swap_test", "orders") as owner:
    swap.swap(owner, load_run(owner, "swap_test", "orders"))
"""


def wait_for(condition):
    deadline = monotonic() + 5
    while not condition():
        assert monotonic() < deadline, "expected database state was never observed"
        sleep(0.005)


@contextmanager
def paused_swap(stage):
    with subprocess.Popen([sys.executable, "-c", WORKER, stage], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            assert select.select([child.stdout], [], [], 10)[0], "swap worker did not pause"
            yield child, int(child.stdout.readline())
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


def finish_worker(app, stage, child, pid):
    if stage in ("commit", "lost_reply"):
        child.stdin.write("continue\n")
        child.stdin.flush()
    if stage == "commit":
        assert child.wait(timeout=5) == 0
    else:
        if stage == "lost_reply":
            wait_for(lambda: app.execute("SELECT phase FROM __shadowswap_runs").fetchone()
                     == ("swapped",))
        child.kill()
        assert child.wait(timeout=5) == -signal.SIGKILL
    wait_for(lambda: not app.execute(
        "SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,)
    ).fetchone())


def client(stack):
    conn = stack.enter_context(connect_demo())
    conn.autocommit = True
    conn.execute("SET search_path TO swap_test")
    assert conn.prepare_threshold is not None
    return conn


def warm_up(clients):
    # Exercise all three real write statements past the default threshold.
    events = []
    insert, update, delete = clients
    for _ in range(insert.prepare_threshold + 1):
        added = request(insert, "traffic", len(events), "insert", None)
        events.append(added)
        events.append(request(update, "traffic", len(events), "update", 1))
        events.append(request(delete, "traffic", len(events), "delete", added["order_id"]))
    assert all(e["status"] == "ok" for e in events), events
    for conn, verb in zip(clients, ("INSERT INTO orders ", "UPDATE orders ", "DELETE FROM orders ")):
        assert conn.execute("""
            SELECT 1 FROM pg_prepared_statements WHERE starts_with(statement, %s)
        """, (verb,)).fetchone()
    return events


def check_writes(app, run, events, queued_at, committed, tmp_path):
    receipts = app.execute("""
        SELECT op, action, order_id, amount FROM load_writes WHERE run_id = 'traffic' ORDER BY op
    """).fetchall()
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    (tmp_path / "receipts.json").write_text(json.dumps(receipts))
    confirmed = [e for e in events if e["status"] == "ok"]
    assert receipts == [(e["op"], e["action"], e["order_id"], e["amount"]) for e in confirmed]

    # Rebuild both expected tables independently from the seed and app receipts.
    rows = {i: i * 10 for i in range(1, 6)}
    before = rows.copy()
    for index, event in enumerate(events):
        if event["status"] != "ok":
            continue
        promoted = committed and index >= queued_at
        assert event["table_oid"] == (run.shadow_oid if promoted else run.source_oid)
        key, amount = event["order_id"], event["amount"]
        if event["action"] == "delete":
            assert rows.pop(key) == amount
        else:
            if event["action"] == "insert":
                assert key not in rows
            else:
                assert rows[key] + 1 == amount
            rows[key] = amount
        if index + 1 == queued_at:
            before = rows.copy()
    assert app.execute("SELECT * FROM orders ORDER BY id").fetchall() == sorted(rows.items())
    if committed:
        assert app.execute("SELECT * FROM orders__old ORDER BY id").fetchall() == sorted(before.items())
    else:
        assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == sorted(rows.items())


@pytest.mark.parametrize("stage,column", [
    ("before_rename", "id"), ("between_renames", "id"), ("before_commit", "id"),
    ("lost_reply", "id"), ("commit", "id"), ("commit", "amount"),
])
def test_queued_writes_and_crash_recovery(app, stage, column, tmp_path):
    committed = stage in ("commit", "lost_reply")
    with ExitStack() as stack:
        warm = [client(stack) for _ in range(3)]
        events = warm_up(warm)
        fresh = [client(stack) for _ in range(3)]
        run = setup_run(column)
        queued_at = len(events)
        writers = list(zip(fresh + warm, ["insert", "update", "delete"] * 2,
                           [None, 1, 2, None, 3, 4]))
        with ThreadPoolExecutor(len(writers)) as pool, paused_swap(stage) as (worker, pid):
            pids = {conn.info.backend_pid for conn, _, _ in writers}
            jobs = [pool.submit(request, conn, "traffic", queued_at + i, action, key)
                    for i, (conn, action, key) in enumerate(writers)]

            def all_blocked():
                waiting = app.execute("""
                    SELECT pid, mode FROM pg_locks WHERE relation = %s AND NOT granted
                      AND %s = ANY(pg_blocking_pids(pid))
                """, (run.source_oid, pid)).fetchall()
                if pids <= {row[0] for row in waiting}:
                    (tmp_path / "swap.json").write_text(json.dumps(dict(
                        stage=stage, column=column, run_id=str(run.run_id), blocker=pid,
                        waiting=waiting, source=run.source_oid, shadow=run.shadow_oid,
                        queued_at=queued_at,
                    )))
                    return True

            wait_for(all_blocked)
            finish_worker(app, stage, worker, pid)
            for i, job in enumerate(jobs):
                event = job.result(timeout=5)
                event.update(pid=writers[i][0].info.backend_pid, prepared=i >= len(fresh))
                events.append(event)

        check_writes(app, run, events, queued_at, committed, tmp_path)
        queued = events[queued_at:]
        assert all(e["status"] == "ok" for e in queued), queued
        retried = [e for e in queued if "retry_error" in e]
        assert retried == (queued[3:] if committed else [])
        assert all(e["retry_error"]["sqlstate"] == "0A000" for e in retried)

        current = recover(run)
        if committed:
            assert current.phase == "swapped"
            with migration_guard(run.schema, run.table) as owner:
                with pytest.raises(ValueError, match="Cannot abort"):
                    abort(owner, current)
        else:
            assert current == run
            with migration_guard(run.schema, run.table) as owner:
                swap(owner, current)
            assert recover(run).phase == "swapped"
            assert app.execute("SELECT * FROM orders ORDER BY id").fetchall() == app.execute(
                "SELECT * FROM orders__old ORDER BY id"
            ).fetchall()


def test_writer_already_holding_source_lock_commits_before_cutover(app, tmp_path):
    run = setup_run()
    with migration_guard(run.schema, run.table) as owner, ThreadPoolExecutor(1) as pool:
        with app.transaction():
            event = request(app, "traffic", 0, "update", 1)
            job = pool.submit(swap, owner, run)
            wait_for(lambda: app.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (owner.info.backend_pid,)
            ).fetchone()[0])
        job.result(timeout=5)
    assert event["status"] == "ok", event
    check_writes(app, run, [event], 1, True, tmp_path)


def test_rewriting_alter_is_invisible_to_a_preexisting_snapshot(app):
    with connect_demo() as old, old.transaction():
        old.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        old.execute("SELECT count(*) FROM swap_test.load_writes")
        with app.transaction():
            app.execute("SET LOCAL lock_timeout = '150ms'")
            app.execute("ALTER TABLE orders ALTER COLUMN amount TYPE bigint")
        assert old.execute("SELECT count(*) FROM swap_test.orders").fetchone() == (0,)
        assert app.execute("SELECT count(*) FROM orders").fetchone() == (5,)


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
def test_refuse_snapshot_predating_backfill(app, isolation):
    with connect_demo() as old:
        old.autocommit = True
        old.execute("SET search_path TO swap_test")
        with old.transaction():
            old.execute(sql.SQL("SET TRANSACTION ISOLATION LEVEL ") + sql.SQL(isolation))
            old.execute("SELECT count(*) FROM load_writes")
            run = setup_run()
            with migration_guard(run.schema, run.table) as owner:
                with pytest.raises(ValueError, match=f"snapshot.*{old.info.backend_pid}"):
                    swap(owner, run)
            assert old.execute("SELECT count(*) FROM orders").fetchone() == (5,)
            event = request(old, "traffic", 0, "update", 5)
            assert (event["status"], event["sqlstate"]) == ("error", "40001")
        assert app.execute("SELECT count(*) FROM load_writes").fetchone() == (0,)
        event = request(old, "traffic", 1, "update", 5)
        assert event["status"] == "ok" and event["table_oid"] == run.source_oid, event
        assert app.execute("SELECT amount FROM orders__shadow WHERE id = 5").fetchone() == (51,)
    with migration_guard(run.schema, run.table) as owner:
        swap(owner, run)
    assert app.execute("SELECT tableoid, amount FROM orders WHERE id = 5").fetchone() == (
        run.shadow_oid, 51,
    )


def test_snapshot_taken_after_verification_can_see_copied_rows(app, monkeypatch):
    from shadowswap import swap as module

    run = setup_run()
    verify = module.verify
    with connect_demo() as reader, reader.transaction():
        reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")

        def take_snapshot(conn, current):
            report = verify(conn, current)
            reader.execute("SELECT count(*) FROM swap_test.load_writes")
            return report

        monkeypatch.setattr(module, "verify", take_snapshot)
        with migration_guard(run.schema, run.table) as owner:
            swap(owner, run)
        assert reader.execute("SELECT count(*) FROM swap_test.orders").fetchone() == (5,)
