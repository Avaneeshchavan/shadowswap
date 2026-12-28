import subprocess
import sys

import pytest

from shadowswap.backfill import backfill
from shadowswap.db import connect_demo
from shadowswap.guard import migration_guard
from shadowswap.recovery import resume
from shadowswap.shadow import create_shadow
from shadowswap.state import load_run
from shadowswap.verify import Verification, VerificationError, verify


@pytest.fixture
def copied(monkeypatch):
    monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 10**9)
    with connect_demo() as app:
        app.autocommit = True
        with app.transaction():
            app.execute("CREATE SCHEMA verify_test")
            app.execute("SET search_path TO verify_test")
            app.execute("CREATE TABLE orders (id integer PRIMARY KEY, amount integer, note text)")
            app.execute("INSERT INTO orders VALUES (1, 10, 'paid'), (2, 20, NULL), (5, 50, 'new')")
        try:
            with migration_guard("verify_test", "orders") as owner:
                create_shadow(owner, "verify_test", "orders", "amount")
                run = resume(owner, load_run(owner, "verify_test", "orders"))
                assert [b.last_key for b in backfill(owner, run, 2)] == [2, 5]
                yield app, owner, load_run(owner, run.schema, run.table)
        finally:
            app.execute("DROP SCHEMA verify_test CASCADE")


@pytest.mark.parametrize("damage, expected", [
    ("UPDATE orders__shadow SET amount = 999 WHERE id = 2", (0, 0, 1, 2)),
    ("DELETE FROM orders__shadow WHERE id = 5", (1, 0, 0, 5)),
    ("INSERT INTO orders__shadow VALUES (99, 990, NULL)", (0, 1, 0, 99)),
], ids=["wrong-value", "missing", "extra"])
def test_verification_stops_on_shadow_damage(copied, damage, expected):
    app, owner, run = copied
    app.execute(damage)
    with pytest.raises(VerificationError) as failure:
        verify(owner, run)
    report = failure.value.report
    print(failure.value)
    assert (report.missing, report.extra, report.different, report.first_bad_key) == expected
    assert load_run(app, run.schema, run.table) == run
    assert app.execute("SELECT id, amount FROM orders ORDER BY id").fetchall() == [
        (1, 10), (2, 20), (5, 50)
    ]


def test_equal_counts_can_hide_all_three_problems(copied):
    app, owner, run = copied
    app.execute("UPDATE orders__shadow SET amount = 999 WHERE id = 2")
    app.execute("DELETE FROM orders__shadow WHERE id = 5")
    app.execute("INSERT INTO orders__shadow VALUES (99, 990, NULL)")
    with pytest.raises(VerificationError) as failure:
        verify(owner, run)
    print(failure.value)
    assert failure.value.report == Verification(3, 3, 1, 1, 1, 2)
    assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [
        (1, 10, "paid"), (2, 999, None), (99, 990, None)
    ]


def test_nulls_and_non_target_columns_are_compared(copied):
    app, owner, run = copied
    assert verify(owner, run) == Verification(3, 3, 0, 0, 0, None)
    app.execute("UPDATE orders__shadow SET note = '' WHERE id = 2")
    app.execute("UPDATE orders__shadow SET note = NULL WHERE id = 1")
    with pytest.raises(VerificationError) as failure:
        verify(owner, run)
    assert failure.value.report == Verification(3, 3, 0, 0, 2, 1)


def test_verification_sees_only_committed_writes_and_keeps_mirroring(copied):
    app, owner, run = copied
    with app.transaction():
        app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
        app.execute("DELETE FROM orders WHERE id = 1")
        app.execute("INSERT INTO orders VALUES (6, 60, NULL), (7, 70, 'paid')")
        assert verify(owner, run) == Verification(3, 3, 0, 0, 0, None)
    assert verify(owner, run) == Verification(4, 4, 0, 0, 0, None)
    assert load_run(app, run.schema, run.table) == run
    app.execute("DELETE FROM orders")
    assert verify(owner, run) == Verification(0, 0, 0, 0, 0, None)


def test_verification_checks_guard_and_trigger_identity(copied):
    app, owner, run = copied
    with pytest.raises(ValueError, match="guard"):
        verify(app, run)
    app.execute("ALTER TABLE orders DISABLE TRIGGER shadowswap_rows")
    with pytest.raises(ValueError, match="changed"):
        verify(owner, run)


def test_same_named_replacement_is_refused(copied):
    app, owner, run = copied
    app.execute("ALTER TABLE orders__shadow RENAME TO original_shadow")
    app.execute("CREATE TABLE orders__shadow AS TABLE orders")
    with pytest.raises(ValueError, match="identity"):
        verify(owner, run)


def test_busy_shadow_retries_after_releasing_source_lock(copied, monkeypatch):
    app, owner, run = copied
    pauses = []

    def release_blocker(delay):
        pauses.append(delay)
        # This would fail if verify still held the source lock during backoff.
        app.execute("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE NOWAIT")
        app.execute("ROLLBACK")

    monkeypatch.setattr("shadowswap.baseline.sleep", release_blocker)
    app.execute("BEGIN")
    try:
        app.execute("LOCK TABLE orders__shadow IN ACCESS EXCLUSIVE MODE")
        assert verify(owner, run).live_rows == 3
    finally:
        app.rollback()
    assert pauses == [0.2]


def test_verification_includes_generated_values(copied):
    app, owner, run = copied
    app.execute("ALTER TABLE orders ADD COLUMN fee bigint GENERATED ALWAYS AS (amount + 1) STORED")
    app.execute("""
        ALTER TABLE orders__shadow ADD COLUMN fee bigint GENERATED ALWAYS AS (amount + 2) STORED
    """)
    with pytest.raises(VerificationError) as failure:
        verify(owner, run)
    assert failure.value.report == Verification(3, 3, 0, 0, 3, 1)


def test_verify_command_handles_widened_quoted_key_and_exits_on_mismatch(copied):
    app, *_ = copied
    app.execute('CREATE TABLE "Bills" ("Bill ID" integer PRIMARY KEY, total integer)')
    app.execute('INSERT INTO "Bills" VALUES (0, 10), (4, 40)')
    with migration_guard("verify_test", "Bills") as owner:
        create_shadow(owner, "verify_test", "Bills", "Bill ID")
        run = resume(owner, load_run(owner, "verify_test", "Bills"))
        assert [b.last_key for b in backfill(owner, run)] == [4]
    command = [sys.executable, "-m", "shadowswap.verify", run.schema, run.table, str(run.run_id)]
    success = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
    assert "Verified 2 rows" in success.stdout
    app.execute('UPDATE "Bills__shadow" SET total = 100 WHERE "Bill ID" = 0')
    failure = subprocess.run(command, capture_output=True, text=True, timeout=10)
    assert failure.returncode == 1
    assert "different=1, first mismatched key=0" in failure.stderr
