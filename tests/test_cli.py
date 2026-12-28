import os
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import pytest

from shadowswap.db import connect_demo, project_dir
from shadowswap.seed import seed_orders
from shadowswap.state import load_run


@pytest.mark.parametrize("target", ["invalid-private-connection-value", "  "])
def test_bad_target_fails_privately_without_using_demo(monkeypatch, target):
    monkeypatch.setenv("SHADOWSWAP_DSN", target)
    monkeypatch.setenv("SHADOWSWAP_DEMO_PORT", "1")
    error = cli("status", success=False)
    assert error.strip() == "Cannot connect using SHADOWSWAP_DSN."


@pytest.fixture
def orders(monkeypatch):
    # CLI subprocesses must use the same disposable database as this fixture.
    monkeypatch.delenv("SHADOWSWAP_DSN", raising=False)
    with connect_demo() as app:
        app.autocommit = True
        with app.transaction():
            app.execute("CREATE SCHEMA cli_test")
            app.execute("SET search_path TO cli_test")
            seed_orders(app, 5)
        try:
            yield app
        finally:
            app.execute("DROP SCHEMA cli_test CASCADE")


def cli(action, *args, success=True):
    result = subprocess.run(
        [sys.executable, "-m", "shadowswap", action, "cli_test", "orders", *map(str, args)],
        input="yes\n", text=True, capture_output=True, timeout=20,
    )
    assert (result.returncode == 0) == success, (result.stdout, result.stderr)
    assert "Traceback" not in result.stderr
    return result.stdout if success else result.stderr


def test_target_uses_its_own_connection_and_requires_space_confirmation(orders, monkeypatch):
    secret = Path(os.environ.get("SHADOWSWAP_DEMO_SECRET", project_dir() / ".postgres-password"))
    monkeypatch.setenv("PGPASSWORD", secret.read_text().strip())
    monkeypatch.setenv("SHADOWSWAP_DSN",
                       f"postgresql://postgres@127.0.0.1:{orders.info.port}/shadowswap")
    monkeypatch.setenv("SHADOWSWAP_DEMO_PORT", "1")
    refused = subprocess.run(
        [sys.executable, "-m", "shadowswap", "run", "cli_test", "orders", "id"],
        input="", text=True, capture_output=True, timeout=20,
    )
    assert refused.returncode and "not confirmed" in refused.stderr
    assert orders.execute("SELECT to_regclass('orders__shadow')").fetchone() == (None,)
    assert "phase=swapped" in cli("run", "id")
    assert "last_key=5" in cli("status")


def test_run_widens_id_and_reports_one_completed_run(orders):
    original = orders.execute("SELECT 'orders'::regclass::oid").fetchone()[0]
    output = cli("run", "id", "--batch-size", 2, "--throttle")
    assert "pause_ms=" in output
    run_id, = orders.execute("SELECT run_id FROM __shadowswap_runs").fetchone()
    saved = load_run(orders, "cli_test", "orders", run_id)
    assert saved.phase == "swapped" and saved.last_key == 5
    assert str(run_id) in output and "swapped" in output
    assert "swapped" in cli("status")
    assert "last_key=5" in cli("status", run_id)
    assert orders.execute("""
        SELECT 'orders__old'::regclass::oid, tableoid, pg_typeof(id)::text
        FROM orders LIMIT 1
    """).fetchone() == (original, saved.shadow_oid, "bigint")
    assert orders.execute("SELECT * FROM orders ORDER BY id").fetchall() == [
        (i, i * 10) for i in range(1, 6)
    ]
    assert orders.execute("INSERT INTO orders(amount) VALUES (60) RETURNING id").fetchone() == (6,)
    assert "swapped" in cli("resume", run_id)
    assert "Cannot abort" in cli("abort", run_id, success=False)
    assert orders.execute("SELECT tableoid, amount FROM orders WHERE id = 6").fetchone() == (
        saved.shadow_oid, 60,
    )


def stop_after_first_batch(app):
    # Block the second batch on row 3. Status must work even while the CLI
    # owns the advisory lock. Kill only our migration subprocess.
    with app.transaction():
        app.execute("SELECT id FROM orders WHERE id = 3 FOR UPDATE")
        with subprocess.Popen(
            [sys.executable, "-m", "shadowswap", "run", "cli_test", "orders", "amount",
             "--batch-size", "2"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as worker:
            try:
                worker.stdin.write("yes\n")
                worker.stdin.flush()
                deadline = monotonic() + 10
                while monotonic() < deadline:
                    if worker.poll() is not None:
                        pytest.fail(str(worker.communicate()))
                    if app.execute("""
                        SELECT 1 FROM pg_locks WHERE NOT granted
                          AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                    """).fetchone():
                        break
                    sleep(0.02)
                else:
                    pytest.fail("No committed first batch")
                run = load_run(app, "cli_test", "orders")
                assert run.last_key == 2
                status = cli("status")
                assert str(run.run_id) in status and "last_key=2" in status
                assert "already running" in cli("abort", run.run_id, success=False)
            finally:
                worker.kill()
                output, _ = worker.communicate(timeout=5)
            assert str(run.run_id) in output
    return run


@pytest.mark.parametrize("action", ["resume", "abort"])
def test_recover_partial_cli_run(orders, action):
    run = stop_after_first_batch(orders)
    orders.execute("UPDATE orders SET amount = 777 WHERE id = 2")
    assert orders.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [(1, 10), (2, 777)]
    assert "No matching migration" in cli(action, uuid4(), success=False)
    assert load_run(orders, "cli_test", "orders") == run
    output = cli(action, run.run_id)
    if action == "resume":
        assert "inserted=3" in output and "swapped" in output
        assert orders.execute("SELECT pg_typeof(amount)::text FROM orders LIMIT 1").fetchone() == ("bigint",)
        expected_oid = run.shadow_oid
    else:
        assert "aborted" in output
        assert "aborted" in cli("status", run.run_id)
        assert "Cannot resume" in cli("resume", run.run_id, success=False)
        assert orders.execute("SELECT to_regclass('orders__shadow')").fetchone() == (None,)
        expected_oid = run.source_oid
    assert orders.execute("SELECT tableoid, amount FROM orders WHERE id = 2").fetchone() == (
        expected_oid, 777,
    )
    assert orders.execute("INSERT INTO orders(amount) VALUES (60) RETURNING id").fetchone() == (6,)


def test_invalid_arguments_fail_before_creating_anything(orders):
    assert "--batch-size must be positive" in cli("run", "id", "--batch-size", 0, success=False)
    for command in ("resume", "abort"):
        assert "run_id" in cli(command, success=False)
    assert orders.execute("SELECT to_regclass('__shadowswap_runs')").fetchone() == (None,)


def test_existing_retired_name_refuses_before_installing_mirroring(orders):
    orders.execute("CREATE TABLE orders__old (keep integer)")
    assert "orders__old" in cli("run", "amount", success=False)
    assert orders.execute("SELECT to_regclass('orders__shadow')").fetchone() == (None,)
    assert orders.execute("SELECT keep FROM orders__old").fetchall() == []


def test_resume_rechecks_rows_before_promoting_a_finished_copy(orders):
    with orders.transaction():
        orders.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        orders.execute("SELECT pg_current_snapshot()")
        assert "snapshot" in cli("run", "amount", success=False)

    run = load_run(orders, "cli_test", "orders")
    assert run.phase == "mirroring" and run.last_key == 5
    orders.execute("UPDATE orders__shadow SET amount = 123 WHERE id = 2")
    assert "different=1" in cli("resume", run.run_id, success=False)
    assert load_run(orders, "cli_test", "orders") == run
    assert orders.execute("SELECT amount FROM orders WHERE id = 2").fetchone() == (20,)
    orders.execute("UPDATE orders SET amount = 777 WHERE id = 2")
    assert "swapped" in cli("resume", run.run_id, "--throttle")
    assert orders.execute("SELECT amount FROM orders WHERE id = 2").fetchone() == (777,)
