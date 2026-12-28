from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from time import monotonic, sleep

import pytest
from psycopg import errors, pq

from shadowswap.backfill import backfill, copy_batch, throttle_pause_ms
from shadowswap.db import connect_demo
from shadowswap.guard import migration_guard
from shadowswap.shadow import create_shadow
from shadowswap.state import load_run, save_progress
from shadowswap.triggers import install_triggers


@pytest.fixture
def migration(monkeypatch):
    monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 10**9)
    with connect_demo() as app, connect_demo() as observer:
        app.autocommit = observer.autocommit = True
        with app.transaction():
            app.execute("CREATE SCHEMA batch_test")
            app.execute("SET search_path TO batch_test")
            app.execute("CREATE TABLE orders (id integer PRIMARY KEY, amount integer NOT NULL)")
            app.execute("INSERT INTO orders VALUES (1, 10), (2, 20), (5, 50)")
        try:
            observer.execute("SET search_path TO batch_test")
            with migration_guard("batch_test", "orders") as owner:
                create_shadow(owner, "batch_test", "orders", "amount")
                install_triggers(owner, "batch_test", "orders", "amount")
                yield app, observer, owner, load_run(owner, "batch_test", "orders")
        finally:
            app.execute("DROP SCHEMA batch_test CASCADE")


def wait_for_blocker(observer, waiting, holder, job):
    deadline = monotonic() + 3
    while monotonic() < deadline and not job.done():
        pids = observer.execute(
            "SELECT pg_blocking_pids(%s)", (waiting.info.backend_pid,)
        ).fetchone()[0]
        if holder.info.backend_pid in pids:
            return True
        sleep(0.001)
    return False


@contextmanager
def paused_copy(migration):
    app, observer, owner, run = migration
    # Pause the copier after it read ID 1, just before the shadow insert.
    # The app's trigger does not take this test-only advisory lock.
    app.execute("""
        CREATE FUNCTION pause_copy() RETURNS boolean LANGUAGE plpgsql AS $$
        BEGIN
            IF current_setting('batch_test.copying', true) = 'yes' THEN
                PERFORM pg_advisory_xact_lock(84031);
            END IF;
            RETURN true;
        END $$
    """)
    app.execute("ALTER TABLE orders__shadow ADD CHECK (batch_test.pause_copy())")
    owner.execute("SET batch_test.copying = 'yes'")
    with ThreadPoolExecutor(1) as pool:
        with observer.transaction():
            observer.execute("SELECT pg_advisory_xact_lock(84031)")
            copy = pool.submit(copy_batch, owner, run, 1)
            assert wait_for_blocker(observer, owner, observer, copy)
            yield
        assert copy.result(timeout=5).retries == 0


@pytest.mark.parametrize("lock", ["SHARE", "KEY SHARE"])
def test_shared_reader_can_lock_the_row_during_copy(migration, lock):
    app, *_ = migration
    with paused_copy(migration):
        row = app.execute(f"SELECT amount FROM orders WHERE id = 1 FOR {lock} NOWAIT").fetchone()
        assert row == (10,)


def race_after_read(migration, write):
    app, observer, owner, _ = migration
    with ThreadPoolExecutor(1) as pool:
        with paused_copy(migration):
            change = pool.submit(app.execute, write)
            assert wait_for_blocker(observer, app, owner, change)
        assert change.result(timeout=5).rowcount == 1


def test_deleted_row_stays_deleted(migration):
    app, *_ = migration
    race_after_read(migration, "DELETE FROM orders WHERE id = 1")
    assert app.execute("SELECT * FROM orders WHERE id = 1").fetchall() == []
    assert app.execute("SELECT * FROM orders__shadow WHERE id = 1").fetchall() == []


def test_older_copy_never_overwrites_newer_value(migration):
    app, *_ = migration
    race_after_read(migration, "UPDATE orders SET amount = 777 WHERE id = 1")
    assert app.execute("SELECT amount FROM orders WHERE id = 1").fetchone() == (777,)
    assert app.execute("SELECT amount FROM orders__shadow WHERE id = 1").fetchone() == (777,)


def test_multirow_writer_commits_while_batch_backs_off(migration, monkeypatch):
    app, observer, owner, run = migration
    rolled_back, retry = Event(), Event()
    delays = []

    def pause_backoff(seconds):
        assert owner.info.transaction_status == pq.TransactionStatus.IDLE
        delays.append(seconds)
        rolled_back.set()
        assert retry.wait(timeout=5)

    monkeypatch.setattr("shadowswap.baseline.sleep", pause_backoff)
    with ThreadPoolExecutor(2) as pool:
        try:
            with app.transaction():
                app.execute("UPDATE orders SET amount = 222 WHERE id = 2")
                copy = pool.submit(copy_batch, owner, run, 3)
                assert wait_for_blocker(observer, owner, app, copy)
                change = pool.submit(app.execute, "UPDATE orders SET amount = 111 WHERE id = 1")
                assert wait_for_blocker(observer, app, owner, change)
                assert change.result(timeout=3).rowcount == 1
            assert rolled_back.wait(timeout=2)
            assert load_run(observer, run.schema, run.table).last_key is None
            assert observer.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [
                (1, 111), (2, 222)
            ]
        finally:
            retry.set()
        batch = copy.result(timeout=5)
    assert delays == [0.2]
    assert (batch.retries, batch.scanned, batch.inserted, batch.last_key) == (1, 3, 1, 5)
    assert load_run(app, run.schema, run.table).last_key == 5
    assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [
        (1, 111), (2, 222), (5, 50)
    ]


def test_real_deadlock_retries_the_whole_batch_after_rollback(migration, monkeypatch):
    app, observer, owner, run = migration
    app.execute("CREATE TABLE upgrade_probe ()")
    failures, delays = [], []

    def writer():
        with app.transaction():
            app.execute("UPDATE orders SET amount = 555 WHERE id = 5")
            app.execute("LOCK TABLE upgrade_probe IN SHARE MODE")
            app.execute("LOCK TABLE upgrade_probe IN ACCESS EXCLUSIVE MODE")

    def conflict_after_checkpoint(conn, active, key):
        nonlocal write
        save_progress(conn, active, key)
        if write is not None:
            return
        # Both hold SHARE and want exclusive access to the same scratch table.
        # PostgreSQL detects the second upgrade immediately, even at a short timeout.
        conn.execute("LOCK TABLE batch_test.upgrade_probe IN SHARE MODE")
        write = pool.submit(writer)
        assert wait_for_blocker(observer, app, owner, write)
        try:
            conn.execute("LOCK TABLE batch_test.upgrade_probe IN ACCESS EXCLUSIVE MODE")
        except errors.DeadlockDetected as exc:
            failures.append(exc.sqlstate)
            raise

    def check_rollback(seconds):
        delays.append(seconds)
        assert owner.info.transaction_status == pq.TransactionStatus.IDLE
        write.result(timeout=5)
        assert load_run(observer, run.schema, run.table) == run
        assert observer.execute("SELECT * FROM orders__shadow").fetchall() == [(5, 555)]

    write = None
    monkeypatch.setattr("shadowswap.backfill.save_progress", conflict_after_checkpoint)
    monkeypatch.setattr("shadowswap.baseline.sleep", check_rollback)
    with ThreadPoolExecutor(1) as pool:
        batch = copy_batch(owner, run, 2)
    assert failures == ["40P01"]
    assert delays == [0.2]
    assert (batch.retries, batch.inserted, batch.last_key) == (1, 2, 2)
    assert load_run(app, run.schema, run.table).last_key == 2
    assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [
        (1, 10), (2, 20), (5, 555)
    ]


def test_failed_checkpoint_rolls_back_the_whole_batch(migration):
    app, _, owner, run = migration
    app.execute("ALTER TABLE __shadowswap_runs ADD CONSTRAINT stop_copy CHECK (last_key IS NULL)")
    with pytest.raises(errors.CheckViolation, match="stop_copy"):
        copy_batch(owner, run, 2)
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == []
    assert load_run(app, run.schema, run.table) == run
    app.execute("ALTER TABLE __shadowswap_runs DROP CONSTRAINT stop_copy")
    assert copy_batch(owner, run, 2).last_key == 2
    assert load_run(app, run.schema, run.table).last_key == 2
    assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [(1, 10), (2, 20)]


def test_unrelated_unique_violation_stops_copy(migration):
    app, _, owner, run = migration
    app.execute("CREATE UNIQUE INDEX unique_amount ON orders__shadow (amount)")
    app.execute("INSERT INTO orders VALUES (6, 20)")
    with pytest.raises(errors.UniqueViolation):
        copy_batch(owner, run, 3)
    assert load_run(app, run.schema, run.table) == run
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(6, 20)]


def test_reject_stale_run_even_if_no_rows_remain(migration):
    app, _, owner, run = migration
    copy_batch(owner, run, 3)
    app.execute("DELETE FROM orders")
    with pytest.raises(ValueError, match="changed"):
        copy_batch(owner, run, 3)


def test_reject_empty_batch_size(migration):
    _, _, owner, run = migration
    with pytest.raises(ValueError, match="positive"):
        copy_batch(owner, run, 0)


def test_backfill_scopes_timeout_below_deadlock_check(migration):
    app, _, owner, run = migration
    owner.execute("SET deadlock_timeout = '200ms'")
    owner.execute("SET lock_timeout = '3s'")
    app.execute("ALTER TABLE orders__shadow ADD CHECK (current_setting('lock_timeout') = '100ms')")
    assert copy_batch(owner, run, 2).inserted == 2
    assert owner.execute("SHOW lock_timeout").fetchone() == ("3s",)


def test_copy_stops_if_mirror_is_disabled_between_batches(migration):
    app, _, owner, run = migration
    batches = backfill(owner, run, 1)
    assert next(batches).last_key == 1
    app.execute("ALTER TABLE orders DISABLE TRIGGER shadowswap_rows")
    with pytest.raises(ValueError, match="changed"):
        next(batches)
    assert load_run(app, run.schema, run.table).last_key == 1


def test_progress_counts_scanned_rows_and_stops_at_original_upper_key(migration):
    app, _, owner, run = migration
    app.execute("UPDATE orders SET amount = amount + 1 WHERE id IN (1, 2)")
    batches = backfill(owner, run, 2)
    first = next(batches)
    assert (first.scanned, first.inserted, first.last_key) == (2, 0, 2)
    assert load_run(app, run.schema, run.table).last_key == 2
    app.execute("INSERT INTO orders VALUES (1000001, 90)")
    second, = batches
    assert (second.scanned, second.inserted, second.last_key) == (1, 1, 5)
    assert load_run(app, run.schema, run.table).last_key == 5
    assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [
        (1, 11), (2, 21), (5, 50), (1000001, 90)
    ]


def test_empty_table_and_nonpositive_keys(migration):
    app, _, owner, run = migration
    app.execute("DELETE FROM orders")
    assert list(backfill(owner, run)) == []
    assert load_run(app, run.schema, run.table) == run
    app.execute("INSERT INTO orders VALUES (-3, 10), (0, 20)")
    assert [b.last_key for b in backfill(owner, run, 1)] == [-3, 0]
    current = load_run(app, run.schema, run.table)
    assert current.last_key == 0
    assert list(backfill(owner, current, 1)) == []


@pytest.mark.parametrize("write, expected", [
    ("DELETE FROM orders WHERE id = 1", [(2, 20), (5, 50)]),
    ("UPDATE orders SET amount = 777 WHERE id = 1", [(1, 777), (2, 20), (5, 50)]),
])
def test_app_locks_first_and_copier_rechecks_row(migration, write, expected):
    app, observer, owner, run = migration
    with ThreadPoolExecutor(1) as pool:
        with app.transaction():
            app.execute(write)
            copy = pool.submit(copy_batch, owner, run, 3)
            assert wait_for_blocker(observer, owner, app, copy)
        batch = copy.result(timeout=5)
    assert (batch.scanned, batch.retries) == (len(expected), 0)
    assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == expected


def test_trial_counts_missing_extra_and_wrong_amount_separately(migration):
    from shadowswap.backfill_trial import compare_orders

    app, _, owner, run = migration
    copy_batch(owner, run, 3)
    app.execute("DELETE FROM orders__shadow WHERE id = 1")
    app.execute("UPDATE orders__shadow SET amount = 99 WHERE id = 2")
    app.execute("INSERT INTO orders__shadow VALUES (7, 70)")
    assert compare_orders(app) == {
        "live_rows": 3, "shadow_rows": 3, "missing": 1, "extra": 1, "different": 1
    }


def test_control_matches_original_window_and_load():
    from shadowswap.backfill_trial import control_window

    report = dict(backfill_start_ns=1001, backfill_end_ns=3027, rate=100, workers=4)
    assert control_window(report) == (1001, 3027)
    with pytest.raises(ValueError, match="workload"):
        control_window(dict(report, rate=200))


def test_throttle_pauses_after_commit_with_locks_released(migration, monkeypatch):
    app, _, owner, run = migration
    ticks = iter([0, 0.050, 1, 1.010, 2, 2.500])
    pauses = []

    def pause(seconds):
        assert owner.info.transaction_status == pq.TransactionStatus.IDLE
        assert load_run(app, run.schema, run.table).last_key == 1
        app.execute("SET lock_timeout = '100ms'")
        app.execute("UPDATE orders SET amount = 777 WHERE id = 1")
        pauses.append(seconds)

    monkeypatch.setattr("shadowswap.backfill.monotonic", lambda: next(ticks))
    monkeypatch.setattr("shadowswap.backfill.sleep", pause)
    batches = list(backfill(owner, run, 1, throttle=True))
    assert pauses == pytest.approx([0.030])
    assert [b.pause_ms for b in batches] == pytest.approx([30, 0, 0])
    assert app.execute("SELECT amount FROM orders__shadow WHERE id = 1").fetchone() == (777,)


@pytest.mark.parametrize("duration,retries,pause", [
    (12, 0, 0), (20, 0, 0), (50, 0, 30), (2000, 0, 100), (12, 1, 100),
])
def test_throttle_uses_only_batch_duration_and_retries(duration, retries, pause):
    assert throttle_pause_ms(duration, retries) == pause


def test_default_does_not_throttle_slow_batches(migration, monkeypatch):
    _, _, owner, run = migration
    ticks = iter([0, 2, 3, 5])
    monkeypatch.setattr("shadowswap.backfill.monotonic", lambda: next(ticks))
    monkeypatch.setattr("shadowswap.backfill.sleep", lambda _: pytest.fail("unexpected pause"))
    assert [b.pause_ms for b in backfill(owner, run, 2)] == [0, 0]


def test_p99_uses_scheduled_arrivals_and_includes_queue_time(migration, monkeypatch, tmp_path):
    import json

    from shadowswap.backfill_trial import measure

    def traffic(owner, clients, schema, output, timing, *, operation):
        # The outliers at 0 and 101 belong to warmup and cooldown.
        timing.append((1, 101))
        for i in range(102):
            latency = i if 1 <= i <= 100 else 999
            print(json.dumps(dict(op=i + 1, scheduled_ns=i, queued_ns=i, finished_ns=i + latency * 1_000_000,
                                  latency_ms=latency, service_ms=1, status="ok")), file=output)
        return 102

    monkeypatch.setattr("shadowswap.baseline.traffic", traffic)
    _, _, owner, run = migration
    _, report = measure(owner, run, tmp_path, "SET search_path TO batch_test", window=(1, 101))
    assert report["p99_during_ms"] == 99
    assert report["slowest_during"]["latency_ms"] == 100
