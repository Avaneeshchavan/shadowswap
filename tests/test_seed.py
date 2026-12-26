import pytest
from psycopg.errors import DuplicateTable

from shadowswap.db import connect_demo
from shadowswap.seed import parse_args, seed_orders


def test_seed_sizes_for_demo_and_benchmark():
    assert parse_args([]).rows == 1_000_000
    args = parse_args(["--benchmark", "--rows", "10000000"])
    assert args.rows == 10_000_000
    assert args.benchmark


@pytest.mark.parametrize("rows", ["0", "-1", "214748365"])
def test_invalid_seed_size_fails_before_connecting(rows):
    with pytest.raises(SystemExit) as error:
        parse_args(["--rows", rows])
    assert error.value.code == 2


@pytest.fixture
def seed_db():
    # Keep test tables away from public.orders and roll them back after each test.
    with connect_demo() as conn, conn.transaction(force_rollback=True):
        conn.execute("CREATE SCHEMA seed_test")
        conn.execute("SET LOCAL search_path TO seed_test")
        yield conn


def test_seed_creates_orders_and_leaves_the_next_id_ready(seed_db):
    assert seed_orders(seed_db, row_count=3) == 3

    rows = seed_db.execute("SELECT id, amount FROM orders ORDER BY id").fetchall()
    assert rows == [(1, 10), (2, 20), (3, 30)]

    new_row = seed_db.execute(
        "INSERT INTO orders (amount) VALUES (500) RETURNING id"
    ).fetchone()
    assert new_row == (4,)


def test_rerun_refuses_to_replace_an_existing_order(seed_db):
    seed_orders(seed_db, row_count=1)
    seed_db.execute("UPDATE orders SET amount = 777 WHERE id = 1")

    # Roll back just the failed attempt so we can still check the original row.
    with pytest.raises(DuplicateTable), seed_db.transaction():
        seed_orders(seed_db, row_count=3)

    assert seed_db.execute("SELECT id, amount FROM orders").fetchall() == [(1, 777)]
