"""Opt-in lock experiment on the local PostgreSQL 16 demo. Allow two vacuum cycles."""

import os
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest
from psycopg import errors

from shadowswap.db import connect_demo
from shadowswap.guard import migration_guard
from shadowswap.shadow import create_shadow
from shadowswap.triggers import install_triggers, remove_triggers


def try_create(conn, timeout):
    start = monotonic()
    try:
        with conn.transaction(force_rollback=True):
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (timeout,))
            conn.execute("""
                CREATE TRIGGER probe BEFORE UPDATE ON vacuum_probe.orders
                FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger()
            """)
    except errors.LockNotAvailable as exc:
        return exc.sqlstate, monotonic() - start
    return "acquired", monotonic() - start


@pytest.mark.skipif(os.getenv("SHADOWSWAP_VACUUM_TEST") != "1", reason="waits for real autovacuum")
@pytest.mark.parametrize("installer", [True, False], ids=["installer", "compare_timeouts"])
def test_create_trigger_during_autovacuum(monkeypatch, installer):
    with connect_demo() as observer, connect_demo() as ddl, ThreadPoolExecutor(1) as pool:
        observer.autocommit = ddl.autocommit = True
        assert ddl.execute("SHOW deadlock_timeout").fetchone() == ("1s",)
        observer.execute("CREATE SCHEMA vacuum_probe")
        try:
            # Slow only this scratch table's scan so both waits can be observed.
            observer.execute("""
                CREATE TABLE vacuum_probe.orders (id integer PRIMARY KEY, amount integer) WITH (
                    autovacuum_vacuum_insert_threshold = 1,
                    autovacuum_vacuum_insert_scale_factor = 0,
                    autovacuum_vacuum_cost_limit = 5, autovacuum_vacuum_cost_delay = 20
                )
            """)
            if installer:
                observer.execute("""
                    ALTER TABLE vacuum_probe.orders SET (autovacuum_vacuum_cost_delay = 5)
                """)
                monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 10**9)
                with migration_guard("vacuum_probe", "orders") as owner:
                    create_shadow(owner, "vacuum_probe", "orders", "amount")
            observer.execute("INSERT INTO vacuum_probe.orders (id) SELECT generate_series(1, 200000)")
            deadline = monotonic() + 125
            while monotonic() < deadline:
                worker = observer.execute("""
                    SELECT v.pid FROM pg_stat_progress_vacuum v JOIN pg_stat_activity a USING (pid)
                    WHERE v.relid = 'vacuum_probe.orders'::regclass AND v.phase = 'scanning heap'
                      AND a.backend_type = 'autovacuum worker' AND a.query NOT LIKE '%wraparound%'
                """).fetchone()
                if worker:
                    break
                sleep(0.05)
            else:
                pytest.fail("No regular autovacuum scan observed")

            if installer:
                retries = []

                def backoff(delay):
                    retries.append(delay)
                    sleep(delay)

                monkeypatch.setattr("shadowswap.baseline.sleep", backoff)
                with migration_guard("vacuum_probe", "orders") as owner:
                    job = pool.submit(install_triggers, owner, "vacuum_probe", "orders", "amount")
                    while not job.done():
                        blockers = observer.execute(
                            "SELECT pg_blocking_pids(%s)", (owner.info.backend_pid,)
                        ).fetchone()[0]
                        if worker[0] in blockers:
                            break
                        sleep(0.005)
                    else:
                        pytest.fail("Installer was never blocked by the observed worker")
                    installed = job.result()
                    print("Installer", owner.info.backend_pid, "worker", worker[0], "backoffs", retries)
                    assert retries
                    # Allow the worker to publish statistics after releasing the lock.
                    deadline = monotonic() + 5
                    while monotonic() < deadline:
                        if observer.execute("""
                            SELECT autovacuum_count FROM pg_stat_all_tables
                            WHERE relid = 'vacuum_probe.orders'::regclass
                        """).fetchone()[0] > 0:
                            break
                        sleep(0.05)
                    else:
                        pytest.fail("No completed autovacuum recorded")
                    observer.execute("UPDATE vacuum_probe.orders SET amount = 777 WHERE id = 2")
                    rows = observer.execute("SELECT * FROM vacuum_probe.orders__shadow").fetchall()
                    assert rows == [(2, 777)]
                    remove_triggers(owner, installed)
                return

            for timeout, expected in [("150ms", "55P03"), ("1500ms", "acquired")]:
                job = pool.submit(try_create, ddl, timeout)
                blocker = None
                while not job.done() and not blocker:
                    blocker = observer.execute("""
                        SELECT w.pid, w.mode, h.pid, h.mode, a.backend_type, v.phase,
                               v.heap_blks_scanned, v.heap_blks_total
                        FROM pg_locks w JOIN pg_locks h USING (database, relation)
                        JOIN pg_stat_activity a ON a.pid = h.pid
                        JOIN pg_stat_progress_vacuum v ON v.pid = h.pid AND v.relid = w.relation
                        WHERE w.pid = %s AND w.relation = 'vacuum_probe.orders'::regclass
                          AND NOT w.granted AND h.granted AND h.pid = ANY(pg_blocking_pids(w.pid))
                    """, (ddl.info.backend_pid,)).fetchone()
                    sleep(0.005)
                outcome, elapsed = job.result()
                print(timeout, blocker, outcome, round(elapsed * 1000, 1), "ms")
                assert blocker and blocker[:6] == (
                    ddl.info.backend_pid, "ShareRowExclusiveLock", worker[0],
                    "ShareUpdateExclusiveLock", "autovacuum worker", "scanning heap",
                )
                assert outcome == expected
                if outcome == "acquired":
                    assert elapsed >= 1, "vacuum finished before the deadlock check"
        finally:
            observer.execute("DROP SCHEMA vacuum_probe CASCADE")
