import json

from shadowswap.dashboard import Monitor


def test_demo_graph_stays_on_traffic_when_another_log_is_newer(tmp_path):
    log = tmp_path / "traffic.jsonl"
    log.write_text(json.dumps(dict(started_at=10, latency_ms=6, action="read",
                                   status="ok", schema="demo")) + "\n")
    (tmp_path / "locks.jsonl").write_text('["unrelated lock sample"]\n')
    monitor = Monitor(tmp_path, traffic=log)
    assert monitor.snapshot(30, now=11)["p95"] == 6
    with log.open("a") as f:
        print(json.dumps(dict(started_at=11, latency_ms=9, action="update",
                              status="ok", schema="demo")), file=f)
    assert monitor.snapshot(30, now=12)["confirmed"] == 1


def test_only_the_current_demo_control_can_signal_the_copier(tmp_path):
    from types import SimpleNamespace

    import pytest
    from fastapi import HTTPException
    from shadowswap.demo import Demo

    demo = Demo(tmp_path, 50_000)
    request = SimpleNamespace(url=SimpleNamespace(hostname="127.0.0.1"), headers={})
    demo.update("Copying", key=500, button="kill")
    with pytest.raises(HTTPException) as refused:
        demo.control("kill", request)
    assert refused.value.status_code == 403
    request.headers["X-ShadowSwap"] = "demo"
    with pytest.raises(HTTPException) as stale:
        demo.control("resume", request)
    assert stale.value.status_code == 409
    assert not demo.action.is_set()
    demo.control("kill", request)
    assert demo.action.is_set()


def test_kill_keeps_writes_live_and_resumes_the_same_run():
    """Use the installed interpreter and a private Compose project, never the seed."""
    import csv
    import subprocess
    import sys
    from pathlib import Path

    result = subprocess.run(
        [sys.executable, "-m", "shadowswap.demo", "--kill", "--headless", "--rows", "2000"],
        text=True, stdout=subprocess.PIPE, check=True, timeout=120,
    )
    folder = Path(result.stdout.split("Evidence in ")[1].splitlines()[0])
    report = json.loads((folder / "results.json").read_text())
    assert f"Resuming {report['run_id']}" in result.stdout
    assert 1000 <= report["checkpoint"] < 2000
    assert report["writes_while_stopped"] > 0
    assert report["identity"]["boundary_ids"][-1] == 2**31 + 1
    assert not (folder / "traffic.active").exists()
    events = [json.loads(line) for line in (folder / "traffic.jsonl").read_text().splitlines()]
    assert all(e["status"] == "ok" for e in events)
    assert len(events) == report["requests"]
    assert sum("retry_error" in e for e in events) == report["recovered"]
    with (folder / "receipts.csv").open() as stream:
        assert len(list(csv.DictReader(stream))) == report["verified"] > 0
    assert {e["table_oid"] for e in events if "table_oid" in e} == {
        report["old_oid"], report["live_oid"]
    }
