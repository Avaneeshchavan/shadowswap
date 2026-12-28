"""Compare two swap lock waits on disposable tables only."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest
from psycopg import errors, sql

from shadowswap.backfill import backfill
from shadowswap.db import connect_demo
from shadowswap.guard import migration_guard
from shadowswap.load import prepare_receipts, request
from shadowswap.recovery import resume
from shadowswap.seed import seed_orders
from shadowswap.shadow import create_shadow
from shadowswap.state import load_run
from shadowswap.swap import SnapshotConflict, swap


def observe(conn, query, params=(), seconds=5):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        row = conn.execute(query, params).fetchone()
        if row:
            return row
        sleep(0.05 if seconds > 5 else 0.003)
    pytest.fail(f"Did not observe {query}")


@pytest.fixture
def scratch(monkeypatch):
    monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 10**9)
    with connect_demo() as db:
        db.autocommit = True
        db.execute("CREATE SCHEMA swap_test")
        try:
            db.execute("SET search_path TO swap_test")
            prepare_receipts(db)
            yield db
        finally:
            db.execute("DROP SCHEMA swap_test CASCADE")


def instrument(owner, monkeypatch, timeout):
    # Override only the experimental long wait on the live table. Keep the
    # normal swap, transaction, retry loop and all other timeouts unchanged.
    execute = owner.execute
    attempts = []

    def timed(query, *args, **kwargs):
        if not isinstance(query, sql.Composed) or query.as_string(owner) != (
            'LOCK TABLE ONLY "swap_test"."orders" IN ACCESS EXCLUSIVE MODE'
        ):
            return execute(query, *args, **kwargs)
        if timeout == 1500:
            execute("SET LOCAL lock_timeout = '1500ms'")
        assert execute("SHOW lock_timeout").fetchone() == (f"{timeout}ms",)
        start = monotonic()
        try:
            result = execute(query, *args, **kwargs)
        except errors.LockNotAvailable as exc:
            attempts.append((exc.sqlstate, round((monotonic() - start) * 1000, 2)))
            raise
        attempts.append(("acquired", round((monotonic() - start) * 1000, 2)))
        return result

    monkeypatch.setattr(owner, "execute", timed)
    return attempts


@pytest.mark.parametrize("blocker", ["app", pytest.param("vacuum", marks=pytest.mark.skipif(
    os.getenv("SHADOWSWAP_VACUUM_TEST") != "1", reason="waits for real autovacuum"
))])
@pytest.mark.parametrize("timeout", [150, 1500])
def test_swap_lock_wait(scratch, monkeypatch, tmp_path, blocker, timeout):
    db = scratch
    assert db.execute("SHOW deadlock_timeout").fetchone() == ("1s",)
    vacuum = blocker == "vacuum"
    seed_orders(db, 120_000 if vacuum else 5)
    if vacuum:
        db.execute("""
            ALTER TABLE orders SET (
                autovacuum_vacuum_insert_threshold = 1, autovacuum_vacuum_insert_scale_factor = 0,
                autovacuum_vacuum_cost_limit = 5, autovacuum_vacuum_cost_delay = 10
            )
        """)
    with migration_guard("swap_test", "orders") as owner, connect_demo() as writer:
        writer.autocommit = True
        writer.execute("SET search_path TO swap_test")
        create_shadow(owner, "swap_test", "orders", "id")
        run = resume(owner, load_run(owner, "swap_test", "orders"))
        list(backfill(owner, run))
        run = load_run(owner, "swap_test", "orders")
        attempts = instrument(owner, monkeypatch, timeout)
        ddl = owner.info.backend_pid
        if vacuum:
            holder, scanned, total = observe(db, """
                SELECT v.pid, v.heap_blks_scanned, v.heap_blks_total
                FROM pg_stat_progress_vacuum v JOIN pg_stat_activity a USING (pid)
                WHERE v.relid = %s AND v.phase = 'scanning heap'
                  AND a.backend_type = 'autovacuum worker' AND a.query NOT LIKE '%%wraparound%%'
            """, (run.source_oid,), seconds=125)
            count = db.execute("SELECT autovacuum_count FROM pg_stat_all_tables WHERE relid = %s",
                               (run.source_oid,)).fetchone()[0]

        with ThreadPoolExecutor(2) as pool:
            with connect_demo() as app:
                if not vacuum:
                    holder = app.info.backend_pid
                    app.execute("UPDATE swap_test.orders SET amount = 777 WHERE id = 1")
                start = monotonic()
                job = pool.submit(swap, owner, run)
                locks = observe(db, """
                    SELECT w.pid, w.mode, h.pid, h.mode, a.backend_type
                    FROM pg_locks w JOIN pg_locks h USING (database, relation)
                    JOIN pg_stat_activity a ON a.pid = h.pid
                    WHERE w.pid = %s AND w.relation = %s AND NOT w.granted
                      AND h.pid = %s AND h.granted AND h.pid = ANY(pg_blocking_pids(w.pid))
                """, (ddl, run.source_oid, holder))
                queued = pool.submit(request, writer, "wait", 1, "update", 2)
                waiter = observe(db, """
                    SELECT pid, mode FROM pg_locks WHERE pid = %s AND relation = %s
                      AND NOT granted AND %s = ANY(pg_blocking_pids(pid))
                """, (writer.info.backend_pid, run.source_oid, ddl))
                if not vacuum:
                    sleep(1.25)  # The application ends its own transaction normally.
            refusal = None
            try:
                job.result(timeout=15)
            except SnapshotConflict as exc:
                # A queued writer can inherit an older xmin from the app.
                # Record a refused attempt separately from lock timeouts.
                assert str(waiter[0]) in str(exc)
                refusal = str(exc)
            event = queued.result(timeout=5)
            if refusal:
                assert load_run(owner, run.schema, run.table) == run
                swap(owner, run)
            elapsed = (monotonic() - start) * 1000

        report = dict(blocker=blocker, timeout_ms=timeout, locks=locks, waiter=waiter,
                      attempts=attempts, snapshot_refusal=refusal,
                      both_finished_ms=round(elapsed, 2), writer=event)
        if vacuum:
            # Allow the worker to publish completion statistics on the retired OID.
            sleep(1.2)
            completed = db.execute("""
                SELECT autovacuum_count FROM pg_stat_all_tables WHERE relid = %s
            """, (run.source_oid,)).fetchone()[0] > count
            report.update(vacuum_finished=completed, scanned=scanned, total=total)
        print(json.dumps(report))
        (tmp_path / "result.json").write_text(json.dumps(report))
        assert locks[1] == "AccessExclusiveLock" and waiter[1] == "RowExclusiveLock"
        assert locks[3] == ("ShareUpdateExclusiveLock" if vacuum else "RowExclusiveLock")
        assert attempts[-1][0] == "acquired"
        assert event["status"] == "ok" and event["amount"] == 21
        assert db.execute("SELECT order_id, amount FROM load_writes").fetchall() == [(2, 21)]
        assert db.execute("SELECT amount FROM orders WHERE id = 2").fetchone() == (21,)
        if not vacuum:
            assert db.execute("SELECT amount FROM orders WHERE id = 1").fetchone() == (777,)
        if timeout == 150:
            assert attempts[0][0] == "55P03" and event["table_oid"] == run.source_oid
            if vacuum:
                assert completed
        else:
            assert len(attempts) == 1 + int(bool(refusal))
            assert event["table_oid"] == (run.source_oid if refusal else run.shadow_oid)
