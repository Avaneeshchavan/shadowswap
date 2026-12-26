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
