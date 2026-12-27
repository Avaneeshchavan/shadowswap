from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg import errors

from shadowswap.db import connect_demo
from shadowswap.guard import MigrationInProgress, migration_guard
from shadowswap.seed import seed_orders


@pytest.fixture
def guard_db():
    # Other sessions must see the test table before they can claim it.
    with connect_demo() as conn:
        conn.autocommit = True
        with conn.transaction():
            conn.execute("CREATE SCHEMA guard_test")
            conn.execute("SET LOCAL search_path TO guard_test")
            seed_orders(conn, 3)
        try:
            yield conn
        finally:
            conn.execute("DROP TABLE guard_test.orders")
            conn.execute("DROP SCHEMA guard_test")


def test_second_run_is_refused_while_first_is_active(guard_db):
    def second_run():
        with migration_guard("guard_test", "orders"):
            pytest.fail("two migrations entered for the same table")

    with ThreadPoolExecutor(1) as pool:
        with migration_guard("guard_test", "orders"):
            job = pool.submit(second_run)
            with pytest.raises(MigrationInProgress, match="guard_test.orders"):
                job.result(timeout=3)

    with migration_guard("guard_test", "orders") as next_run:
        assert not next_run.closed


def test_guard_survives_commit_and_rollback_without_an_open_transaction(guard_db):
    with migration_guard("guard_test", "orders") as owner:
        for rollback in (False, True):
            with owner.transaction(force_rollback=rollback):
                owner.execute("SELECT 1")
            assert guard_db.execute(
                "SELECT xact_start FROM pg_stat_activity WHERE pid = %s",
                (owner.info.backend_pid,),
            ).fetchone() == (None,)
            with pytest.raises(MigrationInProgress), migration_guard("guard_test", "orders"):
                pytest.fail("the transaction ended the guard")


def test_another_schema_can_migrate_a_table_with_the_same_name(guard_db):
    guard_db.execute("CREATE SCHEMA guard_other_test")
    try:
        guard_db.execute("CREATE TABLE guard_other_test.orders (id integer PRIMARY KEY)")
        with migration_guard("guard_test", "orders") as first:
            with migration_guard("guard_other_test", "orders") as second:
                assert first.info.backend_pid != second.info.backend_pid
    finally:
        guard_db.execute("DROP TABLE IF EXISTS guard_other_test.orders")
        guard_db.execute("DROP SCHEMA guard_other_test")


def test_app_can_commit_an_update_during_a_run(guard_db):
    with migration_guard("guard_test", "orders") as owner:
        with guard_db.transaction():
            guard_db.execute("SET LOCAL lock_timeout = '150ms'")
            guard_db.execute("UPDATE guard_test.orders SET amount = 777 WHERE id = 2")
        assert owner.execute("SELECT amount FROM guard_test.orders WHERE id = 2").fetchone() == (777,)


def test_failed_run_releases_the_guard(guard_db):
    with pytest.raises(errors.DivisionByZero):
        with migration_guard("guard_test", "orders") as owner:
            with owner.transaction():
                owner.execute("SELECT 1 / 0")
    assert owner.closed
    with migration_guard("guard_test", "orders") as retry:
        assert not retry.closed


def test_disconnect_releases_the_guard_before_context_exit(guard_db):
    with migration_guard("guard_test", "orders") as owner:
        owner.close()
        with migration_guard("guard_test", "orders") as retry:
            assert not retry.closed


def test_missing_table_cannot_be_claimed(guard_db):
    with pytest.raises(ValueError, match="guard_test.missing"), migration_guard("guard_test", "missing"):
        pytest.fail("claimed a nonexistent table")
