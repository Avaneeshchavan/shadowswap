from types import SimpleNamespace

import pytest
from psycopg import errors, sql

from shadowswap import swap
from shadowswap.backfill import backfill
from shadowswap.db import connect_demo
from shadowswap.guard import migration_guard
from shadowswap.recovery import resume
from shadowswap.shadow import create_shadow
from shadowswap.state import load_run
from shadowswap.verify import VerificationError


@pytest.fixture(params=["serial", "integer GENERATED ALWAYS AS IDENTITY"])
def orders(request, monkeypatch):
    monkeypatch.setattr("shadowswap.shadow.demo_free_bytes", lambda: 10**9)
    with connect_demo() as app:
        app.autocommit = True
        with app.transaction():
            app.execute("CREATE SCHEMA swap_test")
            app.execute("SET search_path TO swap_test")
            app.execute(sql.SQL("""
                CREATE TABLE orders (
                    id {} PRIMARY KEY, amount integer CONSTRAINT positive_amount CHECK (amount > 0)
                )
            """).format(sql.SQL(request.param)))
            app.execute("CREATE INDEX orders_by_amount ON orders(amount)")
        try:
            with migration_guard("swap_test", "orders") as owner:
                yield app, owner, request.param == "serial"
        finally:
            app.execute("DROP SCHEMA swap_test CASCADE")


def copy_orders(owner, column):
    create_shadow(owner, "swap_test", "orders", column)
    run = resume(owner, load_run(owner, "swap_test", "orders"))
    list(backfill(owner, run))
    return load_run(owner, "swap_test", "orders")


def insert(app):
    return app.execute("INSERT INTO orders(amount) VALUES (10) RETURNING id").fetchone()[0]


UPSERT = """
    INSERT INTO orders(id, amount) OVERRIDING SYSTEM VALUE VALUES (1, 777)
    ON CONFLICT ON CONSTRAINT orders_pkey DO UPDATE SET amount = excluded.amount
    RETURNING tableoid, amount
"""


def test_failure_between_renames_restores_original_and_mirror(orders, monkeypatch):
    app, owner, serial = orders
    assert insert(app) == 1
    app.execute("INSERT INTO orders OVERRIDING SYSTEM VALUE VALUES (50, 20)")
    run = copy_orders(owner, "id")
    rename = swap._rename_table

    def fail_after_rename(conn, table, name):
        rename(conn, table, name)
        assert conn.execute("""
            SELECT to_regclass('swap_test.orders'), 'swap_test.orders__old'::regclass::oid,
                   'swap_test.orders__shadow'::regclass::oid
        """).fetchone() == (None, run.source_oid, run.shadow_oid)
        sequence = "orders_id_seq" if serial else "orders__shadow_id_seq"
        assert conn.execute(sql.SQL("SELECT last_value, is_called FROM {}").format(
            sql.Identifier("swap_test", sequence)
        )).fetchone() == (51, False)
        conn.execute("SELECT 1 / 0")

    monkeypatch.setattr(swap, "_rename_table", fail_after_rename)
    with pytest.raises(errors.DivisionByZero):
        swap.swap(owner, run)

    assert load_run(app, "swap_test", "orders") == run
    assert app.execute("SELECT to_regclass('orders__old')").fetchone() == (None,)
    assert app.execute(UPSERT).fetchone() == (run.source_oid, 777)
    assert insert(app) == 2
    assert app.execute("SELECT * FROM orders__shadow ORDER BY id").fetchall() == [
        (1, 777), (2, 10), (50, 20)
    ]


def names(app):
    return app.execute("""
        SELECT indexname, indexdef FROM pg_indexes
        WHERE schemaname = 'swap_test' AND tablename = 'orders'
        UNION ALL
        SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid = 'orders'::regclass ORDER BY 1, 2
    """).fetchall()


def test_amount_swap_preserves_names_stats_and_rolled_back_id_gap(orders, monkeypatch):
    app, owner, _ = orders
    assert insert(app) == 1
    with app.transaction(force_rollback=True):
        assert insert(app) == 2
    run = copy_orders(owner, "amount")
    before = names(app)
    assert app.execute(UPSERT).fetchone() == (run.source_oid, 777)
    stats = "SELECT count(*) FROM pg_statistic WHERE starelid = %s"
    guarded_change = swap.guarded_change
    observed = []

    def observe(conn, source, mode, change):
        if mode == sql.SQL("ACCESS EXCLUSIVE"):
            observed.append(app.execute(stats, (run.shadow_oid,)).fetchone())
        return guarded_change(conn, source, mode, change)

    monkeypatch.setattr(swap, "guarded_change", observe)
    swap.swap(owner, run)
    assert observed == [(2,)]
    assert app.execute(stats, (run.shadow_oid,)).fetchone() == (2,)
    assert names(app) == before
    assert app.execute(UPSERT).fetchone() == (run.shadow_oid, 777)
    assert app.execute("SELECT pg_typeof(amount)::text FROM orders").fetchone() == ("bigint",)
    assert insert(app) == 3
    finished = load_run(app, run.schema, run.table, run.run_id)
    assert finished.phase == "swapped"
    with pytest.raises(ValueError, match="active mirroring"):
        swap.swap(owner, finished)
    with pytest.raises(errors.RaiseException, match="retired"):
        app.execute("DELETE FROM orders__old")
    assert app.execute("SELECT * FROM orders__old").fetchall() == [(1, 777)]


def test_widen_id_crosses_integer_limit_and_survives_retired_table_cleanup(orders):
    app, owner, serial = orders
    app.execute("ALTER SEQUENCE orders_id_seq RESTART WITH 2147483647")
    assert insert(app) == 2**31 - 1
    run = copy_orders(owner, "id")
    seq = "SELECT pg_get_serial_sequence(%s, 'id')::regclass::oid"
    expected = app.execute(seq, ("orders" if serial else "orders__shadow",)).fetchone()
    swap.swap(owner, run)
    assert app.execute(seq, ("orders",)).fetchone() == expected
    assert app.execute("""
        SELECT seqtypid::regtype::text, seqmax FROM pg_sequence WHERE seqrelid = %s
    """, expected).fetchone() == ("bigint", 2**63 - 1)
    app.execute("DROP TABLE orders__old")
    assert insert(app) == 2**31
    assert insert(app) == 2**31 + 1


@pytest.mark.parametrize("case, expected", [
    ("unused", 1), ("manual", 51), ("deleted", 2), ("cached", 6)
])
def test_next_id(orders, case, expected):
    app, owner, _ = orders
    if case == "manual":
        app.execute("INSERT INTO orders OVERRIDING SYSTEM VALUE VALUES (50, 10)")
    elif case == "deleted":
        assert insert(app) == 1
        app.execute("DELETE FROM orders")
    elif case == "cached":
        app.execute("ALTER SEQUENCE orders_id_seq CACHE 5")
        assert insert(app) == 1
    swap.swap(owner, copy_orders(owner, "id"))
    assert insert(app) == expected


def test_swap_refuses_a_damaged_copy_before_renaming(orders):
    app, owner, _ = orders
    assert insert(app) == 1
    run = copy_orders(owner, "amount")
    app.execute("UPDATE orders__shadow SET amount = 42")
    with pytest.raises(VerificationError):
        swap.swap(owner, run)
    assert app.execute("SELECT tableoid, amount FROM orders").fetchone() == (run.source_oid, 10)


def test_unsupported_sequence_leaves_original_generating_ids(orders):
    app, owner, _ = orders
    app.execute("ALTER SEQUENCE orders_id_seq INCREMENT BY 2")
    assert insert(app) == 1
    run = copy_orders(owner, "id")
    with pytest.raises(ValueError, match="increment-one"):
        swap.swap(owner, run)
    assert insert(app) == 3
    assert app.execute("SELECT id FROM orders__shadow ORDER BY id").fetchall() == [(1,), (3,)]


def test_ambiguous_indexes_roll_back_the_sequence_change(orders):
    app, owner, _ = orders
    app.execute("CREATE INDEX another_amount_index ON orders(amount)")
    app.execute("INSERT INTO orders OVERRIDING SYSTEM VALUE VALUES (50, 10)")
    run = copy_orders(owner, "id")
    with pytest.raises(ValueError, match="Ambiguous index"):
        swap.swap(owner, run)
    assert insert(app) == 1


def test_swap_scope_is_checked_before_sql():
    with pytest.raises(ValueError, match="disposable"):
        swap.swap(None, SimpleNamespace(schema="outside_swap_test"))


def test_refuse_a_second_identity_instead_of_resetting_it(orders):
    app, owner, _ = orders
    app.execute("ALTER TABLE orders ADD COLUMN receipt integer GENERATED ALWAYS AS IDENTITY")
    assert insert(app) == 1
    with pytest.raises(ValueError, match="identity outside"):
        create_shadow(owner, "swap_test", "orders", "amount")
    assert app.execute("SELECT to_regclass('orders__shadow')").fetchone() == (None,)
    assert app.execute("INSERT INTO orders(amount) VALUES (10) RETURNING receipt").fetchone() == (2,)
