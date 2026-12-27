import pytest
from psycopg import errors

from shadowswap.db import connect_demo
from shadowswap.guard import migration_guard
from shadowswap.seed import seed_orders
from shadowswap.shadow import create_shadow
from shadowswap.triggers import install_triggers, remove_triggers


@pytest.fixture
def tables(monkeypatch):
    monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 10**9)
    with connect_demo() as app:
        app.autocommit = True
        with app.transaction():
            app.execute("CREATE SCHEMA mirror_test")
            app.execute("SET search_path TO mirror_test")
            seed_orders(app, 3)
        try:
            with migration_guard("mirror_test", "orders") as owner:
                create_shadow(owner, "mirror_test", "orders", "amount")
                yield app, owner
        finally:
            app.execute("DROP SCHEMA mirror_test CASCADE")


def test_insert_mirrors_the_issued_id_without_spending_a_shadow_id(tables):
    app, owner = tables
    install_triggers(owner, "mirror_test", "orders", "amount")
    assert app.execute("INSERT INTO orders (amount) VALUES (40) RETURNING id").fetchone() == (4,)
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(4, 40)]
    assert app.execute("SELECT is_called FROM orders__shadow_id_seq").fetchone() == (False,)


@pytest.fixture
def mirrored(tables):
    app, owner = tables
    install_triggers(owner, "mirror_test", "orders", "amount")
    return app, owner


def test_update_before_copy_inserts_then_updates_the_same_row(mirrored):
    app, _ = mirrored
    app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(2, 777)]
    app.execute("UPDATE orders SET amount = amount + 1 WHERE id = 2")
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(2, 778)]


def test_delete_handles_both_present_and_absent_rows(mirrored):
    app, _ = mirrored
    app.execute("INSERT INTO orders (amount) VALUES (40)")
    app.execute("DELETE FROM orders WHERE id IN (2, 4)")
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == []
    assert app.execute("SELECT id FROM orders ORDER BY id").fetchall() == [(1,), (3,)]


def test_rollback_undoes_insert_update_and_delete_in_both_tables(mirrored):
    app, owner = mirrored
    app.execute("UPDATE orders SET amount = 11 WHERE id = 1")
    with app.transaction(force_rollback=True):
        app.execute("INSERT INTO orders (amount) VALUES (40)")
        app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
        app.execute("DELETE FROM orders WHERE id = 1")
        assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [(2, 777), (4, 40)]
        assert owner.execute("SELECT * FROM mirror_test.orders__shadow").fetchall() == [(1, 11)]
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(1, 11)]
    assert app.execute("SELECT * FROM orders ORDER BY id").fetchall() == [(1, 11), (2, 20), (3, 30)]


def test_key_change_and_truncate_fail_without_losing_rows(mirrored):
    app, _ = mirrored
    app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
    # DEFAULT is a legal way to change an ALWAYS identity key.
    with pytest.raises(errors.RaiseException, match="primary key"):
        app.execute("UPDATE orders SET id = DEFAULT WHERE id = 2")
    with pytest.raises(errors.RaiseException, match="TRUNCATE"):
        app.execute("TRUNCATE orders")
    assert app.execute("SELECT * FROM orders ORDER BY id").fetchall() == [(1, 10), (2, 777), (3, 30)]
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(2, 777)]


def test_abort_removes_only_our_objects_and_can_be_repeated(tables):
    app, owner = tables
    installed = install_triggers(owner, "mirror_test", "orders", "amount")
    app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
    app.execute("""
        CREATE TRIGGER app_trigger BEFORE UPDATE ON orders
        FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger()
    """)
    remove_triggers(owner, installed)
    remove_triggers(owner, installed)
    assert app.execute("""
        SELECT tgname FROM pg_trigger WHERE tgrelid = 'orders'::regclass
    """).fetchall() == [("app_trigger",)]
    assert app.execute("""
        SELECT proname FROM pg_proc WHERE pronamespace = 'mirror_test'::regnamespace
    """).fetchall() == []
    app.execute("UPDATE orders SET amount = 888 WHERE id = 2")
    assert app.execute("SELECT amount FROM orders WHERE id = 2").fetchone() == (888,)
    app.execute("TRUNCATE orders")
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(2, 777)]


def test_abort_refuses_a_replaced_trigger_and_keeps_the_other_one(tables):
    app, owner = tables
    installed = install_triggers(owner, "mirror_test", "orders", "amount")
    app.execute("DROP TRIGGER shadowswap_rows ON orders")
    app.execute("""
        CREATE TRIGGER shadowswap_rows BEFORE UPDATE ON orders
        FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger()
    """)
    with pytest.raises(ValueError, match="changed"):
        remove_triggers(owner, installed)
    assert app.execute("""
        SELECT count(*) FROM pg_trigger WHERE tgrelid = 'orders'::regclass
    """).fetchone() == (2,)
    with pytest.raises(errors.RaiseException, match="TRUNCATE"):
        app.execute("TRUNCATE orders")


def test_unguarded_session_cannot_install_or_remove(tables):
    app, owner = tables
    with pytest.raises(ValueError, match="guard"):
        install_triggers(app, "mirror_test", "orders", "amount")
    installed = install_triggers(owner, "mirror_test", "orders", "amount")
    with pytest.raises(ValueError, match="guard"):
        remove_triggers(app, installed)
    app.execute("INSERT INTO orders (amount) VALUES (40)")
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(4, 40)]


@pytest.mark.parametrize("remove", [False, True], ids=["install", "abort"])
def test_retry_after_an_app_write_restores_settings(tables, monkeypatch, remove):
    app, owner = tables
    owner.execute("SET lock_timeout = '3s'")
    owner.execute("SET statement_timeout = '2s'")
    if remove:
        installed = install_triggers(owner, "mirror_test", "orders", "amount")
    retries = []

    def finish_writer(delay):
        retries.append(delay)
        assert owner.execute("SHOW lock_timeout").fetchone() == ("3s",)
        assert app.execute("""
            SELECT count(*) FROM pg_trigger WHERE tgrelid = 'orders'::regclass
        """).fetchone() == (2 if remove else 0,)
        app.commit()

    monkeypatch.setattr("shadowswap.baseline.sleep", finish_writer)
    app.autocommit = False
    try:
        app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
        if remove:
            remove_triggers(owner, installed)
        else:
            install_triggers(owner, "mirror_test", "orders", "amount")
    finally:
        app.rollback()
        app.autocommit = True
    assert len(retries) == 1
    assert owner.execute("SHOW lock_timeout").fetchone() == ("3s",)
    assert app.execute("SELECT amount FROM orders WHERE id = 2").fetchone() == (777,)
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == ([(2, 777)] if remove else [])


def test_mirror_failure_rolls_back_the_live_statement(mirrored):
    app, _ = mirrored
    app.execute("ALTER TABLE orders__shadow ADD CHECK (amount < 100)")
    with pytest.raises(errors.CheckViolation):
        app.execute("UPDATE orders SET amount = id * 50")
    assert app.execute("SELECT * FROM orders ORDER BY id").fetchall() == [(1, 10), (2, 20), (3, 30)]
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == []


def test_abort_rolls_back_both_drops_if_function_is_still_in_use(tables):
    app, owner = tables
    installed = install_triggers(owner, "mirror_test", "orders", "amount")
    app.execute("CREATE TABLE other (id integer)")
    app.execute(f"""
        CREATE TRIGGER dependent AFTER INSERT ON other
        FOR EACH ROW EXECUTE FUNCTION shadowswap_mirror_{installed.source_oid}()
    """)
    with pytest.raises(errors.DependentObjectsStillExist):
        remove_triggers(owner, installed)
    app.execute("UPDATE orders SET amount = 777 WHERE id = 2")
    assert app.execute("SELECT * FROM orders__shadow").fetchall() == [(2, 777)]
    with pytest.raises(errors.RaiseException, match="TRUNCATE"):
        app.execute("TRUNCATE orders")


def test_abort_refuses_rebound_trigger_with_same_name(tables):
    app, owner = tables
    installed = install_triggers(owner, "mirror_test", "orders", "amount")
    app.execute("""
        CREATE OR REPLACE TRIGGER shadowswap_rows BEFORE UPDATE ON orders
        FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger()
    """)
    with pytest.raises(ValueError, match="changed"):
        remove_triggers(owner, installed)


@pytest.mark.parametrize("change", [
    "ALTER TABLE orders__shadow DROP COLUMN amount",
    "ALTER TABLE orders__shadow DROP CONSTRAINT orders__shadow_pkey",
    "ALTER TABLE orders__shadow ALTER COLUMN amount TYPE integer",
    "INSERT INTO orders__shadow (amount) VALUES (10)",
    "CREATE TRIGGER other BEFORE UPDATE ON orders__shadow FOR EACH ROW "
    "EXECUTE FUNCTION suppress_redundant_updates_trigger()",
])
def test_install_refuses_an_unexpected_shadow_before_affecting_the_app(tables, change):
    app, owner = tables
    app.execute(change)
    with pytest.raises(ValueError, match="shadow"):
        install_triggers(owner, "mirror_test", "orders", "amount")
    assert app.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'orders'::regclass").fetchone() == (0,)
    assert app.execute("INSERT INTO orders (amount) VALUES (40) RETURNING id").fetchone() == (4,)


def test_serial_and_quoted_columns_mirror_the_whole_row(tables):
    app, _ = tables
    app.execute('CREATE TABLE "Invoice" ("Ref" serial PRIMARY KEY, cents integer, "customer name" text)')
    with migration_guard("mirror_test", "Invoice") as conn:
        create_shadow(conn, "mirror_test", "Invoice", "cents")
        install_triggers(conn, "mirror_test", "Invoice", "cents")
        app.execute('INSERT INTO "Invoice" (cents, "customer name") VALUES (10, %s)', ("Alice",))
        app.execute('UPDATE "Invoice" SET "customer name" = NULL')
        with pytest.raises(errors.RaiseException, match="primary key"):
            app.execute('UPDATE "Invoice" SET "Ref" = 12')
        assert app.execute('SELECT * FROM "Invoice__shadow"').fetchall() == [(1, 10, None)]


def test_late_app_trigger_blocks_installation(tables):
    app, owner = tables
    app.execute("""
        CREATE TRIGGER app_trigger BEFORE UPDATE ON orders
        FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger()
    """)
    with pytest.raises(ValueError, match="user-defined trigger"):
        install_triggers(owner, "mirror_test", "orders", "amount")
    assert app.execute("SELECT tgname FROM pg_trigger WHERE tgrelid = 'orders'::regclass").fetchall() == [
        ("app_trigger",)
    ]
