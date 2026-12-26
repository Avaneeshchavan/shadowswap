import json
from io import StringIO

import pytest

from shadowswap.db import connect_demo
from shadowswap.load import run_load
from shadowswap.seed import seed_orders


@pytest.fixture
def load_db():
    # Only this session can see these tables, even across real commits.
    with connect_demo() as conn:
        conn.execute("CREATE TEMP TABLE orders (id integer PRIMARY KEY, amount integer)")
        conn.execute("SET search_path TO pg_temp")
        conn.execute("INSERT INTO orders VALUES (1, 500)")
        conn.commit()
        yield conn


def test_traffic_records_each_committed_update_and_reuses_queries(load_db):
    output = StringIO()
    run_load(load_db, "demo", 16, output)

    events = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [event["action"] for event in events] == ["read", "update"] * 8
    assert all(event["status"] == "ok" and event["latency_ms"] >= 0 for event in events)
    assert load_db.execute("SELECT amount FROM orders").fetchone() == (508,)
    writes = load_db.execute(
        "SELECT op, order_id, amount FROM load_writes WHERE run_id = 'demo' ORDER BY op"
    ).fetchall()
    assert writes == [(2 * i, 1, 500 + i) for i in range(1, 9)]
    prepared = load_db.execute(
        "SELECT statement FROM pg_prepared_statements"
    ).fetchall()
    assert any("UPDATE orders" in query for (query,) in prepared)


def test_failed_receipt_rolls_back_the_update_and_records_an_error(load_db):
    run_load(load_db, "repeat", 2, StringIO())
    # Reusing the same run and operation number violates the receipt's primary key.
    output = StringIO()
    run_load(load_db, "repeat", 3, output)

    before, failed, after = map(json.loads, output.getvalue().splitlines())
    assert failed["status"] == "error"
    assert failed["sqlstate"] == "23505"
    assert before["amount"] == after["amount"] == 501
    assert load_db.execute("SELECT count(*) FROM load_writes").fetchone() == (1,)


def test_missing_update_is_counted_without_a_receipt(load_db, monkeypatch):
    load_db.execute("UPDATE orders SET id = 2")
    load_db.commit()
    monkeypatch.setattr("shadowswap.load.random.randint", lambda low, high: 1)
    output = StringIO()
    errors, missing = run_load(load_db, "gap", 2, output)

    assert (errors, missing) == (0, 2)
    assert [json.loads(line)["status"] for line in output.getvalue().splitlines()] == [
        "missing", "missing"
    ]
    assert load_db.execute("SELECT count(*) FROM load_writes").fetchone() == (0,)


def test_type_change_by_another_session_records_prepared_query_errors():
    # A TEMP table is invisible to the second connection. Create a private test
    # schema and only enter cleanup if we successfully created it.
    with connect_demo() as admin:
        admin.autocommit = True
        admin.execute("SET lock_timeout TO '100ms'")
        admin.execute("CREATE SCHEMA load_plan_test")
        try:
            admin.execute("SET search_path TO load_plan_test")
            seed_orders(admin, row_count=1)
            with connect_demo() as app:
                app.autocommit = True
                app.execute("SET search_path TO load_plan_test")
                run_load(app, "warm", 16, StringIO())
                admin.execute("ALTER TABLE orders ALTER COLUMN amount TYPE bigint")
                output = StringIO()
                run_load(app, "changed", 4, output)

            events = [json.loads(line) for line in output.getvalue().splitlines()]
            failures = [event for event in events if event["status"] == "error"]
            assert {event["action"] for event in failures} == {"read", "update"}
            assert all(event["sqlstate"] == "0A000" for event in failures)
            receipts = admin.execute(
                "SELECT op FROM load_writes WHERE run_id = 'changed' ORDER BY op"
            ).fetchall()
            assert receipts == [
                (event["op"],) for event in events
                if event["action"] == "update" and event["status"] == "ok"
            ]
        finally:
            admin.execute("DROP TABLE IF EXISTS load_plan_test.load_writes, load_plan_test.orders")
            admin.execute("DROP SCHEMA load_plan_test")
