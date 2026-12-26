import subprocess

import pytest

from shadowswap import disk
from shadowswap.db import connect_demo
from shadowswap.seed import seed_orders


def test_estimate_includes_indexes_and_leaves_the_session_unchanged():
    with connect_demo() as conn, conn.transaction(force_rollback=True):
        conn.execute("CREATE SCHEMA disk_test")
        conn.execute("SET LOCAL search_path TO disk_test")
        seed_orders(conn, 3)
        conn.execute("SET LOCAL lock_timeout = '3s'")
        conn.execute("SET TRANSACTION READ ONLY")
        table, indexes = conn.execute(
            "SELECT pg_table_size('orders'), pg_indexes_size('orders')"
        ).fetchone()
        assert indexes > 0
        estimate = disk.estimate_extra_bytes(conn, "disk_test", "orders", "amount")
        assert estimate == 2 * (table + indexes)
        with pytest.raises(ValueError, match="does not exist"):
            disk.estimate_extra_bytes(conn, "disk_test", "orders", "missing")
        assert conn.execute("SHOW lock_timeout").fetchone() == ("3s",)
        assert conn.execute("SELECT last_value, is_called FROM orders_id_seq").fetchone() == (3, True)


def test_size_wait_rolls_back_before_retrying(monkeypatch):
    with connect_demo() as admin:
        admin.autocommit = True
        admin.execute("CREATE SCHEMA disk_lock_test")
        try:
            admin.execute("SET search_path TO disk_lock_test")
            seed_orders(admin, 3)
            with connect_demo() as app, connect_demo() as reader:
                app.execute("LOCK TABLE disk_lock_test.orders IN ACCESS EXCLUSIVE MODE")
                reader.execute("SET LOCAL statement_timeout = '2s'")
                reader.execute("SET LOCAL lock_timeout = '3s'")
                retries = []

                def finish_app_transaction(delay):
                    assert reader.execute("SHOW lock_timeout").fetchone() == ("3s",)
                    retries.append(delay)
                    app.commit()

                monkeypatch.setattr("shadowswap.baseline.sleep", finish_app_transaction)
                assert disk.estimate_extra_bytes(reader, "disk_lock_test", "orders", "amount") > 0
                assert len(retries) == 1
        finally:
            admin.execute("DROP TABLE IF EXISTS disk_lock_test.orders")
            admin.execute("DROP SCHEMA disk_lock_test")


def test_known_space_never_prompts_or_overrides_a_shortage(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("unexpected confirmation"))
    disk.check_space(100, free_bytes=100)
    with pytest.raises(ValueError, match="Insufficient"):
        disk.check_space(100, free_bytes=99)
    with pytest.raises(ValueError, match="Insufficient"):
        disk.check_space(100, free_bytes=0)


@pytest.mark.parametrize("reply", ["", "no", "maybe", None])
def test_unknown_space_stops_without_confirmation(monkeypatch, reply):
    def answer(prompt):
        assert "unknown" in prompt
        if reply is None:
            raise EOFError
        return reply

    monkeypatch.setattr("builtins.input", answer)
    with pytest.raises(ValueError, match="not confirmed"):
        disk.check_space(100, free_bytes=None)


def test_unknown_space_shows_estimate_before_asking(monkeypatch, capsys):
    def confirm(prompt):
        assert capsys.readouterr().out == "Estimated extra space is 123,456 bytes (0.12 MiB).\n"
        assert "yes" in prompt
        return "yes"

    monkeypatch.setattr("builtins.input", confirm)
    disk.check_space(123456, free_bytes=None)


def test_docker_reports_available_bytes_or_unknown(monkeypatch):
    def unavailable(*args, **kwargs):
        raise subprocess.TimeoutExpired("docker", 5)

    monkeypatch.setattr(subprocess, "check_output", unavailable)
    assert disk.demo_free_bytes() is None
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: b"bad output")
    assert disk.demo_free_bytes() is None
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: b"Avail\n  123456\n")
    assert disk.demo_free_bytes() == 123456
