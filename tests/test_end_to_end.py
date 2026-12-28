from types import SimpleNamespace

import pytest

from shadowswap.end_to_end import can_resume, summarize_trial


def test_stalled_requests_count_even_when_they_finish_after_cutover():
    def event(op, due, finish, **extra):
        return dict(op=op, scheduled_ns=due, queued_ns=due, finished_ns=finish,
                    latency_ms=(finish - due) / 1e6, status="ok", **extra)

    events = [
        event(1, 0, 10_000_000),
        event(2, 20_000_000, 200_000_000, retry_error={"sqlstate": "0A000"}),
        event(3, 50_000_000, 350_000_000),
    ]
    result = summarize_trial(events, 3, [(20_000_000, 50_000_000)])
    assert result["p99_during_ms"] == 180
    assert result["no_completion_ms"] == 190
    assert result["errors"] == {"0A000": 1}
    assert result["failed_requests"] == 0


def test_resume_only_known_pre_swap_lock_timeout():
    run = SimpleNamespace(phase="mirroring", source_oid=42, column="amount")
    timeout = "canceling statement due to lock timeout"
    assert can_resume(timeout, [run], 42, "amount")
    assert not can_resume(timeout, [run], 42, "id")
    assert not can_resume("connection lost", [run], 42, "amount")
    assert not can_resume(timeout, [], 42, "amount")
    assert not can_resume(timeout, [run], 43, "amount")
    run.phase = "swapped"
    assert not can_resume(timeout, [run], 42, "amount")


def test_recovery_delay_is_part_of_the_operation_and_failures_stay_visible():
    events = [
        dict(op=i, scheduled_ns=t, queued_ns=t, finished_ns=t + 1, latency_ms=0.000001,
             status="missing" if i == 2 else "ok")
        for i, t in enumerate((0, 50_000_000, 110_000_000), start=1)
    ]
    attempts = [(10_000_000, 20_000_000), (90_000_000, 100_000_000)]
    report = summarize_trial(events, 3, attempts)
    assert report["operation_ms"] == 90
    assert report["scheduled"]["during"] == 1
    assert report["failed_requests"] == 1
    assert report["errors"] == {"missing": 1}
    with pytest.raises(ValueError, match="Incomplete"):
        summarize_trial(events, 4, attempts)


def test_cleanup_retries_only_after_rollback_in_a_verified_trial(monkeypatch, tmp_path):
    from contextlib import nullcontext
    from unittest.mock import MagicMock
    from psycopg.errors import LockNotAvailable
    from shadowswap import end_to_end

    admin = MagicMock()
    admin.execute.side_effect = [LockNotAvailable()] * 10 + [None, None]
    pauses = []
    monkeypatch.setattr(end_to_end, "observe", lambda folder: nullcontext())
    monkeypatch.setattr("shadowswap.baseline.sleep", pauses.append)
    monkeypatch.setattr(end_to_end, "sleep", pauses.append)
    assert end_to_end.cleanup(admin, tmp_path, None) == 10
    assert admin.transaction.call_count == 11
    assert admin.transaction.return_value.__exit__.call_count == 11
    assert len(pauses) == 10


def test_id_baseline_widens_identity_and_generates_past_integer_limit(monkeypatch):
    from shadowswap import baseline, end_to_end
    from shadowswap.db import connect_demo
    from shadowswap.seed import seed_orders

    monkeypatch.setattr(baseline, "wait_until", lambda deadline: None)
    with connect_demo() as conn, conn.transaction(force_rollback=True):
        conn.execute("CREATE SCHEMA id_baseline_seed")
        conn.execute("SET LOCAL search_path TO id_baseline_seed")
        seed_orders(conn, 3)
        baseline.copy_orders(conn, "id_baseline_seed", "id_baseline_test", 3)
        conn.execute("SET LOCAL search_path TO id_baseline_test")
        conn.execute("INSERT INTO orders (amount) VALUES (40)")
        conn.execute("DELETE FROM orders WHERE id = 4")
        baseline.rewrite(conn, "id_baseline_test", 0, [], column="id")
        assert conn.execute("""
            SELECT pg_typeof(id)::text, pg_typeof(amount)::text FROM orders LIMIT 1
        """).fetchone() == ("bigint", "integer")
        probe = end_to_end.verify_identity(conn, 4)
        assert probe["next_id"] == 5
        assert probe["boundary_ids"] == [2**31 - 1, 2**31, 2**31 + 1]
        assert conn.execute("SELECT count(*) FROM orders").fetchone() == (3,)
