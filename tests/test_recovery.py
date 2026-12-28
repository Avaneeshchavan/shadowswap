import select
import signal
import subprocess
import sys
from time import monotonic, sleep

import pytest
from psycopg import errors

from shadowswap.backfill import backfill, copy_batch
from shadowswap.db import connect_demo
from shadowswap.guard import migration_guard
from shadowswap.seed import seed_orders
from shadowswap.shadow import create_shadow
from shadowswap.state import load_run, save_progress
from shadowswap.recovery import abort, resume
from shadowswap.triggers import install_triggers, remove_triggers


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 10**9)
    with connect_demo() as conn:
        conn.autocommit = True
        with conn.transaction():
            conn.execute("CREATE SCHEMA recovery_test")
            conn.execute("SET search_path TO recovery_test")
            seed_orders(conn, 3)
        try:
            yield conn
        finally:
            conn.execute("DROP SCHEMA recovery_test CASCADE")


def test_shadow_and_first_checkpoint_are_visible_together(app):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
    assert app.execute("""
        SELECT phase, source_oid = 'orders'::regclass, shadow_name,
               shadow_oid = 'orders__shadow'::regclass, target_column, key_column,
               trigger_objects, last_key
        FROM __shadowswap_runs WHERE source_name = 'orders'
    """).fetchone() == ("shadow_ready", True, "orders__shadow", True, "amount", "id", None, None)


def test_database_remembers_exact_trigger_objects_until_removal(app):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        installed = install_triggers(owner, "recovery_test", "orders", "amount")
        phase, objects = app.execute("SELECT phase, trigger_objects FROM __shadowswap_runs").fetchone()
        assert phase == "mirroring"
        assert objects == [list(obj) for obj in installed.objects]
        assert len(objects) == 3
        remove_triggers(owner, installed)
        assert app.execute("SELECT phase, trigger_objects FROM __shadowswap_runs").fetchone() == (
            "detached", None
        )


def test_failed_state_update_rolls_back_the_installation(app):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        app.execute("ALTER TABLE __shadowswap_runs ADD CHECK (phase = 'shadow_ready')")
        with pytest.raises(errors.CheckViolation):
            install_triggers(owner, "recovery_test", "orders", "amount")
    assert app.execute("SELECT phase FROM __shadowswap_runs").fetchone() == ("shadow_ready",)
    assert app.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'orders'::regclass").fetchone() == (0,)
    assert app.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'recovery_test'::regnamespace").fetchone() == (0,)


def test_replacement_shadow_with_identical_columns_is_refused(app):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        app.execute("ALTER TABLE orders__shadow RENAME TO retired")
        app.execute("CREATE TABLE orders__shadow (LIKE retired INCLUDING ALL)")
        with pytest.raises(ValueError, match="shadow"):
            install_triggers(owner, "recovery_test", "orders", "amount")


def test_resume_recognizes_mirrored_rows_and_preserves_checkpoint(app):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        run = load_run(owner, "recovery_test", "orders")
        active = resume(owner, run)
        assert active.phase == "mirroring"
        app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
        assert copy_batch(owner, active, 1).last_key == 1
    with migration_guard("recovery_test", "orders") as owner:
        recovered = resume(owner, load_run(owner, "recovery_test", "orders"))
        assert recovered.last_key == 1
        assert recovered.objects == active.objects
        assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [(1, 10), (2, 777)]


def test_abort_rolls_back_removal_if_shadow_has_a_dependent_view(app):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        active = resume(owner, load_run(owner, "recovery_test", "orders"))
        app.execute("CREATE VIEW still_needed AS SELECT id FROM orders__shadow")
        with pytest.raises(errors.DependentObjectsStillExist):
            abort(owner, active)
        assert load_run(app, "recovery_test", "orders") == active
        app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
        assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(2, 777)]


@pytest.mark.parametrize("operation", [resume, abort])
@pytest.mark.parametrize("ddl", [
    "ALTER TABLE orders DISABLE TRIGGER shadowswap_rows",
    "ALTER TABLE orders__shadow RENAME TO old_shadow; "
    "CREATE TABLE orders__shadow (LIKE old_shadow INCLUDING ALL)",
    "ALTER TABLE orders RENAME TO old_source; CREATE TABLE orders (LIKE old_source INCLUDING ALL)",
])
def test_recovery_refuses_changed_objects(app, operation, ddl):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        active = resume(owner, load_run(owner, "recovery_test", "orders"))
    app.execute(ddl)
    with migration_guard("recovery_test", "orders") as owner, pytest.raises(ValueError, match="changed"):
        operation(owner, active)
    assert load_run(app, "recovery_test", "orders") == active
    assert app.execute("SELECT to_regclass('orders__shadow')").fetchone() == ("orders__shadow",)


# Pause only this test worker. No timing sleeps or kill switches in the tool.
WORKER = """
import sys
from shadowswap import backfill, recovery, shadow, triggers
from shadowswap.guard import migration_guard
from shadowswap.recovery import resume
from shadowswap.state import load_run, save_progress

def pause(stage):
    if sys.argv[1] == stage:
        print('paused', owner.info.backend_pid, file=sys.stderr, flush=True)
        sys.stdin.readline()

def record_phase(*args):
    change_phase(*args)
    pause('during_abort' if args[2] == 'aborted' else 'during_install')

def record_shadow(*args):
    create_record(*args)
    pause('during_shadow')

def checkpoint(*args):
    save_progress(*args)
    pause('during_checkpoint')

backfill.save_progress = checkpoint
shadow.demo_free_bytes = lambda: 10**9
create_record = shadow.record_shadow
shadow.record_shadow = record_shadow
change_phase = triggers.change_phase
triggers.change_phase = record_phase
recovery.change_phase = record_phase
with migration_guard('recovery_test', 'orders') as owner:
    shadow.create_shadow(owner, 'recovery_test', 'orders', 'amount')
    pause('shadow_ready')
    run = resume(owner, load_run(owner, 'recovery_test', 'orders'))
    pause('mirroring')
    if sys.argv[1] == 'during_abort':
        recovery.abort(owner, run)
    backfill.copy_batch(owner, run, 1)
    pause('checkpoint')
"""


def kill_worker(app, stage):
    with subprocess.Popen(
        [sys.executable, "-c", WORKER, stage], stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as worker:
        try:
            assert select.select([worker.stderr], [], [], 10)[0], "worker did not pause"
            message, pid = worker.stderr.readline().split()
            assert message == "paused"
        finally:
            worker.kill()
            assert worker.wait(timeout=5) == -signal.SIGKILL
    # The client can exit before PostgreSQL releases its session guard.
    deadline = monotonic() + 5
    while app.execute("SELECT 1 FROM pg_stat_activity WHERE pid = %s", (int(pid),)).fetchone():
        assert monotonic() < deadline, "killed worker's database session is still active"
        sleep(0.01)


def command(action, run_id):
    return subprocess.run(
        [sys.executable, "-m", "shadowswap.recovery", action, "recovery_test", "orders", str(run_id)],
        text=True, capture_output=True, timeout=15, check=True,
    ).stdout


def test_killing_uncommitted_shadow_creation_leaves_no_partial_setup(app):
    kill_worker(app, "during_shadow")
    assert app.execute("""
        SELECT to_regclass('orders__shadow'), to_regclass('__shadowswap_runs')
    """).fetchone() == (None, None)
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        assert load_run(app, "recovery_test", "orders").phase == "shadow_ready"


@pytest.mark.parametrize("stage", [
    "shadow_ready", "during_install", "mirroring", "during_checkpoint", "checkpoint", "during_abort",
])
def test_fresh_process_resumes_after_sigkill(app, stage):
    kill_worker(app, stage)
    saved = load_run(app, "recovery_test", "orders")
    ready = stage in ("shadow_ready", "during_install")
    assert saved.phase == ("shadow_ready" if ready else "mirroring")
    assert saved.last_key == (1 if stage == "checkpoint" else None)
    assert app.execute("SELECT count(*) FROM orders__shadow").fetchone() == (int(stage == "checkpoint"),)
    app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
    assert app.execute("SELECT * FROM orders__shadow WHERE id = 2").fetchall() == (
        [] if ready else [(2, 777)]
    )
    assert "mirroring" in command("resume", saved.run_id)
    current = load_run(app, "recovery_test", "orders")
    assert current.shadow_oid == saved.shadow_oid and current.last_key == saved.last_key
    if not ready:
        assert current.objects == saved.objects
    app.execute("UPDATE orders SET amount = amount + 1 WHERE id = 2")
    assert app.execute("SELECT * FROM orders__shadow WHERE id = 2").fetchone() == (2, 778)
    with migration_guard("recovery_test", "orders") as owner:
        batches = list(backfill(owner, current, batch_size=2))
    assert sum(b.scanned for b in batches) == (2 if stage == "checkpoint" else 3)
    assert load_run(app, "recovery_test", "orders").last_key == 3
    assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [
        (1, 10), (2, 778), (3, 30)
    ]


@pytest.mark.parametrize("stage", ["shadow_ready", "mirroring", "checkpoint"])
def test_fresh_process_aborts_after_sigkill_and_keeps_live_writes(app, stage):
    kill_worker(app, stage)
    saved = load_run(app, "recovery_test", "orders")
    app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
    assert "aborted" in command("abort", saved.run_id)
    assert load_run(app, "recovery_test", "orders", saved.run_id).phase == "aborted"
    assert app.execute("SELECT to_regclass('orders__shadow')").fetchone() == (None,)
    assert app.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'orders'::regclass").fetchone() == (0,)
    assert app.execute("SELECT * FROM orders ORDER BY id").fetchall() == [(1, 10), (2, 777), (3, 30)]
    assert app.execute("INSERT INTO orders (amount) VALUES (40) RETURNING id").fetchone() == (4,)


def test_old_run_id_cannot_abort_a_new_run(app):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        first = abort(owner, load_run(owner, "recovery_test", "orders"))
        create_shadow(owner, "recovery_test", "orders", "amount")
        second = resume(owner, load_run(owner, "recovery_test", "orders"))
    assert first.run_id != second.run_id
    assert "aborted" in command("abort", first.run_id)
    assert load_run(app, "recovery_test", "orders") == second
    app.execute("UPDATE orders SET amount = 500 WHERE id = 1")
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(1, 500)]


def test_progress_rejects_missing_transaction_wrong_owner_or_stale_key(app):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        active = resume(owner, load_run(owner, "recovery_test", "orders"))
        with pytest.raises(ValueError, match="transaction"):
            save_progress(owner, active, 1)
        with pytest.raises(ValueError, match="guard"), app.transaction():
            save_progress(app, active, 1)
        with owner.transaction():
            owner.execute("INSERT INTO recovery_test.orders__shadow OVERRIDING SYSTEM VALUE VALUES (1, 10)")
            save_progress(owner, active, 1)
        with pytest.raises(ValueError, match="checkpoint"), owner.transaction():
            save_progress(owner, active, 2)
        current = load_run(app, "recovery_test", "orders")
        with pytest.raises(ValueError, match="checkpoint"), owner.transaction():
            save_progress(owner, current, 0)
        assert load_run(app, "recovery_test", "orders").last_key == 1


def test_recovery_rejects_unknown_state_table(app):
    with migration_guard("recovery_test", "orders") as owner:
        create_shadow(owner, "recovery_test", "orders", "amount")
        saved = load_run(owner, "recovery_test", "orders")
        app.execute("ALTER TABLE __shadowswap_runs RENAME TO original_runs")
        app.execute("CREATE TABLE __shadowswap_runs AS TABLE original_runs")
        with pytest.raises(ValueError, match="state table"):
            abort(owner, saved)
    assert app.execute("SELECT to_regclass('orders__shadow')").fetchone() == ("orders__shadow",)
