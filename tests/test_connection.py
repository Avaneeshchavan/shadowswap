import traceback
from pathlib import Path

import psycopg
import pytest

from shadowswap.db import connect_demo, connect_target, demo_env


def test_target_errors_drop_driver_details_and_frame_locals(monkeypatch):
    def fail(conninfo, **kwargs):
        raise psycopg.OperationalError(f"failed with {conninfo}")

    monkeypatch.setenv("SHADOWSWAP_DSN", "fake-private-target")
    assert "SHADOWSWAP_DSN" not in demo_env()
    monkeypatch.setattr(psycopg, "connect", fail)
    with pytest.raises(psycopg.OperationalError) as caught:
        connect_target()
    error = caught.value
    report = traceback.TracebackException.from_exception(error, capture_locals=True)
    assert "fake-private-target" not in "".join(report.format())
    assert error.__context__ is None and error.__cause__ is None


def test_demo_database_can_store_and_read_an_integer():
    with connect_demo() as conn:
        assert conn.info.dbname == "shadowswap"
        assert conn.info.server_version >= 160000

        conn.execute("CREATE TEMP TABLE connection_check (amount integer NOT NULL)")
        conn.execute("INSERT INTO connection_check (amount) VALUES (%s)", (500,))
        conn.commit()

        row = conn.execute("SELECT amount FROM connection_check").fetchone()
        assert row == (500,)


@pytest.mark.parametrize("benchmark", [False, True])
@pytest.mark.parametrize("failure", [psycopg.OperationalError, ValueError, OSError])
def test_failed_connection_keeps_password_out_of_errors_and_frames(monkeypatch, benchmark, failure):
    def fake_password(path):
        return "fake-credential-123"

    def fail(**kwargs):
        raise failure(f"cannot connect with password={kwargs['password']}")

    monkeypatch.delenv("SHADOWSWAP_DEMO_PORT", raising=False)
    monkeypatch.setattr(Path, "read_text", fake_password)
    monkeypatch.setattr(psycopg, "connect", fail)
    with pytest.raises(psycopg.OperationalError) as caught:
        connect_demo(benchmark=benchmark)

    error = caught.value
    report = traceback.TracebackException.from_exception(error, capture_locals=True)
    assert fake_password(None) not in "".join(report.format())
    assert error.__context__ is None and error.__cause__ is None
    assert "127.0.0.1:55432" in str(error)
