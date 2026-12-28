import json

from shadowswap.dashboard import Monitor


def record(second, ms, action="read", status="ok"):
    return json.dumps(dict(
        action=action, started_at=second, latency_ms=ms, status=status,
        order_id=1, worker=1, workers=4, schema="public",
    )) + "\n"


def test_monitor_handles_partial_lines_gaps_and_new_runs(tmp_path):
    monitor = Monitor(tmp_path)
    assert monitor.snapshot(30, now=100) is None
    path = tmp_path / "first.jsonl"
    path.write_text(record(100, 2) + record(100, 6, "update") + record(103, 1)[:-1])
    first = monitor.snapshot(30, now=101)
    assert first["total"] == 2
    assert first["p50"] == 2 and first["p95"] == 6
    with path.open("a") as f:
        f.write("\n" + record(103, 4, "delete", "error"))
    view = monitor.snapshot(30, now=104)
    assert view["total"] == 4
    assert view["errors"] == 1
    assert view["confirmed"] == 1
    assert [point["second"] for point in view["series"]] == [100, 103]
    assert monitor.snapshot(30, now=120)["idle"]
    assert monitor.snapshot(30, now=120)["total"] == 4
    path.rename(tmp_path / "first.done")
    (tmp_path / "second.jsonl").write_text(record(150, 12, "insert"))
    replacement = monitor.snapshot(30, now=151)
    assert replacement["run"] == "second"
    assert replacement["total"] == replacement["confirmed"] == 1


def test_latency_uses_completion_time_and_stays_in_window(tmp_path):
    (tmp_path / "run.jsonl").write_text(
        record(50, 10) + record(99, 4000) + record(104, 3, "update", "missing")
    )
    monitor = Monitor(tmp_path)
    narrow = monitor.snapshot(30, now=104)
    assert narrow["series"][0]["second"] == 103
    assert narrow["peak"] == 4000
    assert narrow["missing"] == 1
    assert narrow["confirmed"] == 0
    assert narrow["total"] == 2
    assert monitor.snapshot(60, now=104)["total"] == 3


def test_stalled_workers_advance_the_clock_without_fake_samples(tmp_path):
    (tmp_path / "run.jsonl").write_text(record(100, 1))
    active = tmp_path / "run.active"
    active.touch()
    monitor = Monitor(tmp_path)
    stalled = monitor.snapshot(30, now=106)
    assert stalled["end"] == 106 and stalled["stalled"] == 6
    assert len(stalled["series"]) == 1
    assert monitor.snapshot(30, now=140)["p95"] is None
    active.unlink()
    assert monitor.snapshot(30, now=141)["end"] == 100


def test_baseline_uses_actual_finish_without_adding_wait_twice(tmp_path):
    directory = tmp_path / "baseline_test"
    directory.mkdir()
    event = json.loads(record(103, 4010))
    event.update(scheduled_at=99, completed_at=103.01)
    (directory / "trial.jsonl").write_text(json.dumps(event) + "\n")
    data = Monitor(tmp_path).snapshot(30, now=104)
    assert data["last"] == 103
    assert data["peak"] == 4010


def test_recovered_write_counts_once_and_retains_the_original_error(tmp_path):
    event = json.loads(record(103, 4, "update"))
    event.update(retry_error=dict(status="error", sqlstate="0A000", error="cached plan"))
    (tmp_path / "run.jsonl").write_text(json.dumps(event) + "\n")
    view = Monitor(tmp_path).snapshot(30, now=103)
    assert view["total"] == view["confirmed"] == view["errors"] == 1
    assert view["failures"][0]["sqlstate"] == "0A000"
