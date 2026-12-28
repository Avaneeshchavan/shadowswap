import csv

import pytest
from psycopg import errors

from shadowswap.baseline import copy_orders, retry_lock, save_summary, summarize, timed_request
from shadowswap.db import connect_demo
from shadowswap.seed import seed_orders


def test_request_includes_time_spent_waiting_for_a_worker(monkeypatch):
    # Scheduled at 1s, put on the queue 1ms late, picked up at 3s, finished at 3.01s.
    times = iter([3_000_000_000, 3_010_000_000])
    monkeypatch.setattr("shadowswap.baseline.monotonic_ns", lambda: next(times))
    event = timed_request(lambda: {"op": 1}, 0, 1_000_000_000, 1_001_000_000)
    assert event["latency_ms"] == 2010
    assert event["wait_ms"] == 2000
    assert event["service_ms"] == 10


def test_gap_uses_completion_order_and_counts_errors_as_responses(tmp_path):
    # Operations complete out of order. An error is still a client response.
    events = [
        dict(op=2, scheduled_ns=120_000_000, queued_ns=460_000_000, finished_ns=500_000_000,
             latency_ms=380, status="error", sqlstate="0A000"),
        dict(op=1, scheduled_ns=0, queued_ns=1_000_000, finished_ns=50_000_000,
             latency_ms=50, status="ok"),
        dict(op=3, scheduled_ns=600_000_000, queued_ns=601_000_000, finished_ns=610_000_000,
             latency_ms=10, status="ok"),
    ]
    result = summarize(events, 100_000_000, 450_000_000)
    assert result["alter_ms"] == 350
    assert result["slowest"]["op"] == 2
    assert result["no_completion_ms"] == 450
    assert result["errors"] == {"0A000": 1}
    assert result["scheduled"] == {"before": 1, "during": 1, "after": 1}
    assert result["queued"] == {"before": 1, "after": 2}

    result.update(run="trial", rate=100, workers=4, verified_writes=0)
    save_summary(tmp_path, [result])
    with (tmp_path / "summary.csv").open() as source:
        row = next(csv.DictReader(source))
    assert row["queued_during"] == "0"
    assert float(row["no_completion_ms"]) == 450
    assert row["errors"] == "1"


def test_retried_request_retains_first_error_in_summary():
    events = [
        dict(scheduled_ns=1, queued_ns=1, finished_ns=2, latency_ms=1, status="ok",
             retry_error=dict(status="error", sqlstate="0A000")),
        dict(scheduled_ns=3, queued_ns=3, finished_ns=4, latency_ms=1, status="error",
             sqlstate="23505", retry_error=dict(status="error", sqlstate="0A000")),
    ]
    result = summarize(events, 1, 4)
    assert result["requests"] == 2
    assert result["errors"] == {"0A000": 2, "23505": 1}


def test_trial_copy_owns_a_fresh_sequence_and_preserves_source():
    with connect_demo() as conn, conn.transaction(force_rollback=True):
        conn.execute("CREATE SCHEMA baseline_seed_test")
        conn.execute("SET LOCAL search_path TO baseline_seed_test")
        seed_orders(conn, 3)
        copy_orders(conn, "baseline_seed_test", "baseline_trial_test", 3)
        row = conn.execute(
            "INSERT INTO baseline_trial_test.orders(amount) VALUES (500) RETURNING id"
        ).fetchone()
        assert row == (4,)
        assert conn.execute("SELECT last_value FROM baseline_seed_test.orders_id_seq").fetchone() == (3,)
        assert conn.execute("SELECT count(*) FROM baseline_seed_test.orders").fetchone() == (3,)
        assert conn.execute(
            "SELECT id, amount FROM baseline_trial_test.orders ORDER BY id"
        ).fetchall() == [(1, 10), (2, 20), (3, 30), (4, 500)]


def test_lock_retry_backs_off_and_stops_on_other_errors(monkeypatch):
    pauses = []
    monkeypatch.setattr("shadowswap.baseline.sleep", pauses.append)

    def blocked():
        raise errors.LockNotAvailable()

    with pytest.raises(errors.LockNotAvailable):
        retry_lock(blocked)
    assert len(pauses) == 9
    assert 0 < pauses[0] < pauses[-1] <= 1

    def unknown_outcome():
        raise errors.ConnectionFailure()

    pauses.clear()
    with pytest.raises(errors.ConnectionFailure):
        retry_lock(unknown_outcome)
    assert not pauses


def test_only_opted_in_operations_retry_deadlocks_and_stop_after_ten_attempts(monkeypatch):
    delays = []
    monkeypatch.setattr("shadowswap.baseline.sleep", delays.append)

    def deadlock():
        raise errors.DeadlockDetected()

    with pytest.raises(errors.DeadlockDetected):
        retry_lock(deadlock)
    assert not delays
    with pytest.raises(errors.DeadlockDetected):
        retry_lock(deadlock, retry_deadlocks=True)
    assert delays == [0.2, 0.4, 0.8] + [1.0] * 6
