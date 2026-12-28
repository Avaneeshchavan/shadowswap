import pytest
from psycopg import errors, sql

from shadowswap.db import connect_demo
from shadowswap.guard import migration_guard
from shadowswap.seed import seed_orders
from shadowswap.shadow import create_shadow


@pytest.fixture
def orders_db(monkeypatch):
    # The table must be visible to the separate migration and app sessions.
    with connect_demo() as conn:
        conn.autocommit = True
        with conn.transaction():
            conn.execute("CREATE SCHEMA shadow_test")
            conn.execute("SET search_path TO shadow_test")
            seed_orders(conn, 3)
        try:
            monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 10**9)
            yield conn
        finally:
            conn.execute("DROP SCHEMA shadow_test CASCADE")


def test_creates_empty_shadow_and_widens_only_its_amount(orders_db):
    with migration_guard("shadow_test", "orders") as conn:
        name = create_shadow(conn, "shadow_test", "orders", "amount")
    assert name == "orders__shadow"
    assert orders_db.execute("SELECT * FROM orders__shadow").fetchall() == []
    assert orders_db.execute("SELECT * FROM orders ORDER BY id").fetchall() == [
        (1, 10), (2, 20), (3, 30)
    ]
    assert orders_db.execute("""
        SELECT table_name, column_name, data_type, is_nullable, identity_generation
        FROM information_schema.columns
        WHERE table_schema = 'shadow_test' AND table_name IN ('orders', 'orders__shadow')
        ORDER BY table_name, ordinal_position
    """).fetchall() == [
        ("orders", "id", "integer", "NO", "ALWAYS"),
        ("orders", "amount", "integer", "NO", None),
        ("orders__shadow", "id", "integer", "NO", "ALWAYS"),
        ("orders__shadow", "amount", "bigint", "NO", None),
    ]
    assert orders_db.execute("""
        SELECT pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid = 'orders__shadow'::regclass AND contype = 'p'
    """).fetchone() == ("PRIMARY KEY (id)",)


def test_swap_plan_analyze_collects_stats_on_the_populated_shadow(orders_db):
    with migration_guard("shadow_test", "orders") as owner:
        create_shadow(owner, "shadow_test", "orders", "amount")
    stats = """
        SELECT attname FROM pg_stats
        WHERE schemaname = 'shadow_test' AND tablename = 'orders__shadow' ORDER BY attname
    """
    with orders_db.transaction(force_rollback=True):
        orders_db.execute("SET LOCAL lock_timeout = '150ms'")
        orders_db.execute("INSERT INTO orders__shadow OVERRIDING SYSTEM VALUE SELECT * FROM orders")
        assert orders_db.execute(stats).fetchall() == []
        orders_db.execute("ANALYZE orders__shadow")
        assert orders_db.execute(stats).fetchall() == [("amount",), ("id",)]
        assert orders_db.execute(
            "SELECT reltuples FROM pg_class WHERE oid = 'orders__shadow'::regclass"
        ).fetchone() == (3,)


def test_swap_plan_original_names_support_named_upserts(orders_db):
    # Isolate the naming requirement on disposable objects. Do not switch tables.
    orders_db.execute("CREATE INDEX orders_by_amount ON orders(amount)")
    orders_db.execute("ALTER TABLE orders ADD CONSTRAINT positive_amount CHECK (amount > 0)")
    with migration_guard("shadow_test", "orders") as owner:
        create_shadow(owner, "shadow_test", "orders", "amount")
    upsert = """
        INSERT INTO orders__shadow (id, amount) OVERRIDING SYSTEM VALUE VALUES (1, 777)
        ON CONFLICT ON CONSTRAINT orders_pkey DO UPDATE SET amount = excluded.amount
        RETURNING id, amount
    """
    with orders_db.transaction(force_rollback=True):
        orders_db.execute("SET LOCAL lock_timeout = '150ms'")
        orders_db.execute("INSERT INTO orders__shadow OVERRIDING SYSTEM VALUE SELECT * FROM orders")
        with pytest.raises(errors.UndefinedObject), orders_db.transaction():
            orders_db.execute(upsert)
        pk, index = orders_db.execute("""
            SELECT (SELECT conname FROM pg_constraint
                    WHERE conrelid = 'orders__shadow'::regclass AND contype = 'p'),
                   (SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                    WHERE i.indrelid = 'orders__shadow'::regclass AND NOT i.indisprimary)
        """).fetchone()
        orders_db.execute("ALTER TABLE orders RENAME CONSTRAINT orders_pkey TO retired_pkey")
        orders_db.execute("ALTER INDEX orders_by_amount RENAME TO retired_by_amount")
        orders_db.execute(sql.SQL(
            "ALTER TABLE orders__shadow RENAME CONSTRAINT {} TO orders_pkey"
        ).format(sql.Identifier(pk)))
        orders_db.execute(sql.SQL(
            "ALTER INDEX {} RENAME TO orders_by_amount"
        ).format(sql.Identifier(index)))
        assert orders_db.execute("""
            SELECT indexname FROM pg_indexes WHERE schemaname = 'shadow_test'
            AND tablename = 'orders__shadow' ORDER BY indexname
        """).fetchall() == [("orders_by_amount",), ("orders_pkey",)]
        assert orders_db.execute("""
            SELECT conname FROM pg_constraint WHERE conrelid = 'orders__shadow'::regclass
            ORDER BY conname
        """).fetchall() == [("orders_pkey",), ("positive_amount",)]
        assert orders_db.execute(upsert).fetchone() == (1, 777)
        assert orders_db.execute("SELECT amount FROM orders WHERE id = 1").fetchone() == (10,)


def test_explicit_ids_leave_both_identity_sequences_untouched(orders_db):
    with migration_guard("shadow_test", "orders") as conn:
        create_shadow(conn, "shadow_test", "orders", "amount")
    assert orders_db.execute("""
        SELECT pg_get_serial_sequence('orders', 'id')::regclass = 'orders_id_seq'::regclass,
               pg_get_serial_sequence('orders__shadow', 'id')::regclass
                   = 'orders__shadow_id_seq'::regclass
    """).fetchone() == (True, True)
    orders_db.execute(
        "INSERT INTO orders__shadow (id, amount) OVERRIDING SYSTEM VALUE VALUES (2, 20)"
    )
    assert orders_db.execute("SELECT last_value, is_called FROM orders_id_seq").fetchone() == (3, True)
    assert orders_db.execute(
        "SELECT last_value, is_called FROM orders__shadow_id_seq"
    ).fetchone() == (1, False)
    assert orders_db.execute("INSERT INTO orders (amount) VALUES (40) RETURNING id").fetchone() == (4,)


def test_serial_shadow_cannot_spend_live_ids(orders_db):
    orders_db.execute("CREATE TABLE invoices (ref serial PRIMARY KEY, amount integer DEFAULT 10)")
    orders_db.execute("INSERT INTO invoices DEFAULT VALUES")
    with migration_guard("shadow_test", "invoices") as conn:
        create_shadow(conn, "shadow_test", "invoices", "amount")
    with pytest.raises(errors.NotNullViolation):
        orders_db.execute("INSERT INTO invoices__shadow DEFAULT VALUES")
    assert orders_db.execute(
        "INSERT INTO invoices__shadow (ref) VALUES (1) RETURNING amount"
    ).fetchone() == (10,)
    assert orders_db.execute(
        "SELECT pg_get_serial_sequence('invoices', 'ref')::regclass = 'invoices_ref_seq'::regclass"
    ).fetchone() == (True,)
    assert orders_db.execute("INSERT INTO invoices DEFAULT VALUES RETURNING ref").fetchone() == (2,)


def test_refuses_a_shared_sequence_default(orders_db):
    orders_db.execute("CREATE SEQUENCE shared_ids")
    orders_db.execute("""
        CREATE TABLE payments (
            id integer PRIMARY KEY DEFAULT nextval('shared_ids'), amount integer
        )
    """)
    with migration_guard("shadow_test", "payments") as conn, pytest.raises(ValueError, match="sequence"):
        create_shadow(conn, "shadow_test", "payments", "amount")
    assert orders_db.execute("SELECT to_regclass('payments__shadow')").fetchone() == (None,)
    assert orders_db.execute("SELECT is_called FROM shared_ids").fetchone() == (False,)


def test_refuses_to_create_without_the_table_guard(orders_db):
    with pytest.raises(ValueError, match="guard"):
        create_shadow(orders_db, "shadow_test", "orders", "amount")
    assert orders_db.execute("SELECT to_regclass('orders__shadow')").fetchone() == (None,)


def test_replacement_under_the_same_name_is_not_guarded(orders_db):
    with migration_guard("shadow_test", "orders") as conn:
        orders_db.execute("ALTER TABLE orders RENAME TO original")
        orders_db.execute("CREATE TABLE orders (id integer PRIMARY KEY, amount integer)")
        with pytest.raises(ValueError, match="guard"):
            create_shadow(conn, "shadow_test", "orders", "amount")
    assert orders_db.execute("SELECT to_regclass('orders__shadow')").fetchone() == (None,)


def test_existing_shadow_is_never_replaced(orders_db):
    orders_db.execute("CREATE TABLE orders__shadow AS SELECT 777 AS value")
    with migration_guard("shadow_test", "orders") as conn, pytest.raises(errors.DuplicateTable):
        create_shadow(conn, "shadow_test", "orders", "amount")
    assert orders_db.execute("SELECT * FROM orders__shadow").fetchall() == [(777,)]


def test_refuses_a_shadow_name_postgres_would_truncate(orders_db):
    table = "é" * 30
    orders_db.execute(sql.SQL("ALTER TABLE orders RENAME TO {}").format(sql.Identifier(table)))
    with migration_guard("shadow_test", table) as conn, pytest.raises(ValueError, match="too long"):
        create_shadow(conn, "shadow_test", table, "amount")


def test_creation_cannot_extend_an_existing_transaction(orders_db):
    with migration_guard("shadow_test", "orders") as conn, conn.transaction():
        with pytest.raises(ValueError, match="transaction"):
            create_shadow(conn, "shadow_test", "orders", "amount")


def test_insufficient_space_leaves_no_shadow(orders_db, monkeypatch):
    monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 0)
    with migration_guard("shadow_test", "orders") as conn, pytest.raises(ValueError, match="Insufficient"):
        create_shadow(conn, "shadow_test", "orders", "amount")
    assert orders_db.execute("SELECT to_regclass('orders__shadow')").fetchone() == (None,)


def test_create_rolls_back_a_lock_timeout_then_retries(orders_db, monkeypatch):
    with connect_demo() as app, migration_guard("shadow_test", "orders") as conn:
        conn.execute("SET lock_timeout = '3s'")
        conn.execute("SET statement_timeout = '2s'")
        retries = []

        def block_after_sizing():
            app.execute("LOCK TABLE shadow_test.orders IN ACCESS EXCLUSIVE MODE")
            return 10**9

        def release_after_rollback(delay):
            assert conn.execute("SHOW lock_timeout").fetchone() == ("3s",)
            assert orders_db.execute("SELECT to_regclass('orders__shadow')").fetchone() == (None,)
            retries.append(delay)
            app.commit()

        monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", block_after_sizing)
        monkeypatch.setattr("shadowswap.baseline.sleep", release_after_rollback)
        create_shadow(conn, "shadow_test", "orders", "amount")
        assert len(retries) == 1
        assert conn.execute("SHOW lock_timeout").fetchone() == ("3s",)
    assert orders_db.execute("SELECT count(*) FROM orders__shadow").fetchone() == (0,)


def test_failed_widening_rolls_back_table_and_identity_sequence(orders_db):
    orders_db.execute("ALTER TABLE orders ADD tax integer GENERATED ALWAYS AS (amount / 10) STORED")
    with migration_guard("shadow_test", "orders") as conn, pytest.raises(errors.FeatureNotSupported):
        create_shadow(conn, "shadow_test", "orders", "amount")
    assert orders_db.execute("""
        SELECT to_regclass('orders__shadow'), to_regclass('orders__shadow_id_seq')
    """).fetchone() == (None, None)
    assert orders_db.execute("SELECT id, amount, tax FROM orders WHERE id = 2").fetchone() == (2, 20, 2)
