"""Read completed requests from the latest local run, independently of Postgres."""

import json
import math
import time
from collections import Counter, defaultdict
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from shadowswap.load import request_errors


def latency(values):
    """Nearest rank: p95 covers at least 95 percent of the samples."""
    ordered = sorted(values)
    n = len(ordered)
    if not n:
        return {"p50": None, "p95": None, "peak": None}
    return {
        "p50": ordered[math.ceil(n * 0.50) - 1],
        "p95": ordered[math.ceil(n * 0.95) - 1],
        "peak": ordered[-1],
    }


class Monitor:
    def __init__(self, folder: Path, *, traffic: Path | None = None):
        self.folder = folder
        self.traffic = traffic
        self.path = None
        self.offset = 0
        self.buckets = defaultdict(list)
        self.lock = Lock()

    def _refresh(self):
        path = self.traffic or max(self.folder.rglob("*.jsonl"), default=None,
                                   key=lambda p: p.stat().st_mtime_ns)
        if path is None:
            self.buckets.clear()
            self.path = None
            return
        if path != self.path or path.stat().st_size < self.offset:
            self.path = path
            self.offset = 0
            self.buckets.clear()

        with path.open("rb") as log:
            log.seek(self.offset)
            # Stop at the size seen on entry, even under sustained writes.
            end = path.stat().st_size
            while self.offset < end:
                line = log.readline()
                if not line.endswith(b"\n"):
                    break  # Retry the unfinished record on the next poll.
                event = json.loads(line)
                self.offset = log.tell()
                # A fixed-rate trial's latency also includes time before dispatch.
                second = int(event.get("completed_at", event["started_at"] + event["latency_ms"] / 1000))
                self.buckets[second].append(event)
                self.buckets.pop(second - 300, None)

        if self.buckets:
            oldest = max(self.buckets) - 299
            for second in list(self.buckets):
                if second < oldest:
                    del self.buckets[second]

    def snapshot(self, window: int, now: float):
        with self.lock:
            self._refresh()
            if not self.buckets:
                return None
            last_second = max(self.buckets)
            active = self.path.with_suffix(".active").exists()
            end = max(int(now), last_second) if active else last_second
            seconds = sorted(t for t in self.buckets if t > end - window)
            series = []
            events = []
            for second in seconds:
                group = self.buckets[second]
                events.extend(group)
                series.append(dict(second=second, count=len(group),
                                   **latency(e["latency_ms"] for e in group)))
            last = self.buckets[last_second][-1]
            failures = [e | err for e in events for err in request_errors(e)]
            return {
                "run": self.path.stem,
                "schema": last.get("schema", "public"),
                "workers": last.get("workers", 1),
                "end": end,
                "last": last_second,
                "idle": not active,
                "stalled": end - last_second,
                "series": series,
                "total": len(events),
                "mix": Counter(e["action"] for e in events),
                "missing": sum(e["status"] == "missing" for e in events),
                "errors": len(failures),
                "confirmed": sum(e["status"] == "ok" and e["action"] != "read" for e in events),
                "recent": events[-6:][::-1],
                "failures": failures[-6:][::-1],
                **latency(e["latency_ms"] for e in events),
            }


WEB = Path(__file__).with_name("web")
monitor = Monitor(Path("runs"))
app = FastAPI(title="ShadowSwap")
app.mount("/assets", StaticFiles(directory=WEB), name="assets")


@app.get("/")
def dashboard():
    return FileResponse(WEB / "index.html")


@app.get("/api/metrics")
def metrics(window: int = Query(60, ge=1, le=300)):
    return monitor.snapshot(window, time.time())
