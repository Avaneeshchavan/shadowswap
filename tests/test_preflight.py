import pytest

from shadowswap.db import connect_demo
from shadowswap.preflight import preflight
from shadowswap.seed import seed_orders


@pytest.fixture
def orders_db():
    with connect_demo() as conn, conn.transaction(force_rollback=True):
        conn.execute("CREATE SCHEMA preflight_test")
        conn.execute("SET LOCAL search_path TO preflight_test")
        seed_orders(conn, 3)
        yield conn


def snapshot(conn):
    rows = conn.execute("SELECT * FROM orders ORDER BY id").fetchall()
    objects = conn.execute("""
        SELECT c.oid, c.relname, c.relkind, a.attnum, a.attname, a.atttypid,
               a.attnotnull, a.attidentity
        FROM pg_class AS c
        LEFT JOIN pg_attribute AS a ON a.attrelid = c.oid AND a.attnum > 0
        WHERE c.relnamespace = 'preflight_test'::regnamespace
        ORDER BY c.oid, a.attnum
    """).fetchall()
    keys = conn.execute("""
        SELECT conname, pg_get_constraintdef(oid)
        FROM pg_constraint WHERE conrelid = 'orders'::regclass ORDER BY conname
    """).fetchall()
    sequence = conn.execute("SELECT last_value, is_called FROM orders_id_seq").fetchone()
    return rows, objects, keys, sequence


def test_preflight_finds_the_primary_key_without_changing_orders(orders_db):
    before = snapshot(orders_db)
    assert preflight(orders_db, "preflight_test", "orders", "amount") == "id"
    assert snapshot(orders_db) == before


def test_preflight_uses_the_requested_schema_even_for_an_empty_table(orders_db):
    orders_db.execute("CREATE SCHEMA other_test")
    orders_db.execute("CREATE TABLE other_test.orders (amount integer, ref integer PRIMARY KEY)")
    orders_db.execute("SET TRANSACTION READ ONLY")
    assert preflight(orders_db, "other_test", "orders", "amount") == "ref"


@pytest.mark.parametrize(
    "setup, table, column, reason",
    [
        (None, "missing", "amount", "table preflight_test.missing does not exist"),
        ("CREATE VIEW totals AS SELECT amount FROM orders", "totals", "amount",
         "preflight_test.totals must be an ordinary table"),
        (None, "orders", "price", "column preflight_test.orders.price does not exist"),
        ("ALTER TABLE orders ALTER COLUMN amount TYPE bigint", "orders", "amount",
         "column preflight_test.orders.amount must be integer"),
        ("ALTER TABLE orders DROP CONSTRAINT orders_pkey, ADD UNIQUE (id)", "orders", "amount",
         "preflight_test.orders has no primary key"),
        ("ALTER TABLE orders DROP CONSTRAINT orders_pkey, ADD PRIMARY KEY (id, amount)",
         "orders", "amount", "preflight_test.orders needs a single-column primary key"),
        ("ALTER TABLE orders ALTER COLUMN id TYPE bigint", "orders", "amount",
         "primary key preflight_test.orders.id must be integer"),
    ],
)
def test_preflight_explains_refusal_without_changes(orders_db, setup, table, column, reason):
    if setup:
        orders_db.execute(setup)
    before = snapshot(orders_db)
    with pytest.raises(ValueError) as error:
        preflight(orders_db, "preflight_test", table, column)
    assert str(error.value) == reason
    assert snapshot(orders_db) == before


@pytest.mark.parametrize(
    "setup, reason",
    [
        (
            "CREATE TABLE payments (order_id integer REFERENCES orders(id))",
            "is referenced by a foreign key",
        ),
        (
            "CREATE TABLE customers (id integer PRIMARY KEY);"
            "ALTER TABLE orders ADD COLUMN customer_id integer REFERENCES customers(id)",
            "has an outgoing foreign key",
        ),
        (
            "CREATE VIEW order_ids AS SELECT id FROM orders",
            "has a dependent view or materialized view",
        ),
        (
            "CREATE MATERIALIZED VIEW totals AS SELECT count(*) FROM orders",
            "has a dependent view or materialized view",
        ),
        (
            "CREATE PUBLICATION preflight_pub FOR TABLE orders",
            "belongs to a logical replication publication",
        ),
        (
            "CREATE PUBLICATION preflight_pub FOR TABLES IN SCHEMA preflight_test",
            "belongs to a logical replication publication",
        ),
        (
            "CREATE PUBLICATION preflight_pub FOR ALL TABLES",
            "belongs to a logical replication publication",
        ),
        ("CREATE TABLE archive () INHERITS (orders)", "has inheritance children"),
        (
            "CREATE TABLE base_orders (amount integer); ALTER TABLE orders INHERIT base_orders",
            "inherits from another table",
        ),
        (
            "CREATE TRIGGER skip_noop BEFORE UPDATE ON orders FOR EACH ROW "
            "EXECUTE FUNCTION suppress_redundant_updates_trigger()",
            "has a user-defined trigger",
        ),
        ("GRANT SELECT ON orders TO PUBLIC", "has nondefault table privileges"),
        ("GRANT SELECT (id) ON orders TO PUBLIC", "has nondefault column privileges"),
        (
            "GRANT USAGE ON SEQUENCE orders_id_seq TO PUBLIC",
            "owns a sequence with nondefault privileges",
        ),
        ("ALTER TABLE orders ENABLE ROW LEVEL SECURITY", "has row-level security settings"),
        ("ALTER TABLE orders FORCE ROW LEVEL SECURITY", "has row-level security settings"),
        ("CREATE POLICY allowed ON orders USING (true)", "has a row-level security policy"),
    ],
)
def test_preflight_refuses_unsupported_dependencies(orders_db, setup, reason):
    orders_db.execute(setup)
    orders_db.execute("SET TRANSACTION READ ONLY")
    before = snapshot(orders_db)
    with pytest.raises(ValueError) as error:
        preflight(orders_db, "preflight_test", "orders", "amount")
    assert str(error.value) == f"preflight_test.orders {reason}"
    assert snapshot(orders_db) == before


def test_preflight_ignores_other_tables_and_revoked_grants(orders_db):
    orders_db.execute("CREATE SCHEMA other_test")
    orders_db.execute("CREATE TABLE other_test.orders (id integer PRIMARY KEY)")
    orders_db.execute("CREATE VIEW order_ids AS SELECT id FROM other_test.orders")
    orders_db.execute("CREATE PUBLICATION preflight_pub FOR TABLE other_test.orders")
    orders_db.execute("GRANT SELECT ON orders TO PUBLIC")
    orders_db.execute("REVOKE SELECT ON orders FROM PUBLIC")
    orders_db.execute("SET TRANSACTION READ ONLY")
    assert preflight(orders_db, "preflight_test", "orders", "amount") == "id"


@pytest.mark.parametrize("table", ["by_id", "by_id_default"])
def test_preflight_refuses_partition_parent_and_child(orders_db, table):
    orders_db.execute(
        "CREATE TABLE by_id (id integer PRIMARY KEY, amount integer) PARTITION BY RANGE (id)"
    )
    orders_db.execute("CREATE TABLE by_id_default PARTITION OF by_id DEFAULT")
    orders_db.execute("SET TRANSACTION READ ONLY")
    with pytest.raises(ValueError, match="partition"):
        preflight(orders_db, "preflight_test", table, "amount")
