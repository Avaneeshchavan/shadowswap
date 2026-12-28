"""Alternate plain ALTER with the throttled CLI on six fresh disposable copies."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from math import ceil
from pathlib import Path
from threading import Event
from time import monotonic_ns, sleep
from uuid import uuid4

from psycopg import errors, sql

from shadowswap import baseline
from shadowswap.baseline import retry_lock
from shadowswap.db import connect_demo
from shadowswap.disk import check_space, demo_free_bytes, estimate_extra_bytes
from shadowswap.load import prepare_receipts
from shadowswap.state import run_history


def summarize_trial(events, sent, attempts):
    if sorted(e["op"] for e in events) != list(range(1, sent + 1)):
        raise ValueError("Incomplete traffic log. Retaining trial.")
    start, end = attempts[0][0], attempts[-1][1]
    report = baseline.summarize(events, start, end, operation="operation")
    if any(set(report[k]) != {"before", "during", "after"} for k in ("scheduled", "queued")):
        raise ValueError("Traffic did not span the operation. Retaining trial.")
    latencies = sorted(e["latency_ms"] for e in events if start <= e["scheduled_ns"] < end)
    report.update(
        attempts_ns=attempts,
        p99_during_ms=latencies[ceil(.99 * len(latencies)) - 1],
        failed_requests=sum(e["status"] != "ok" for e in events),
        recovered=sum("retry_error" in e and e["status"] == "ok" for e in events),
    )
    return report


def can_resume(message, runs, original):
    return (message == "canceling statement due to lock timeout" and len(runs) == 1
            and runs[0].phase == "mirroring" and runs[0].source_oid == original
            and runs[0].column == "amount")


def watch_locks(observer, folder, stopped):
    # Collect evidence while the lock request still exists. Never cancel a blocker.
    with (folder / "locks.jsonl").open("a") as output:
        observer.autocommit = True
        while not stopped.is_set():
            for row in observer.execute("""
                SELECT clock_timestamp(), w.pid, c.relname, w.mode, a.pid,
                       a.backend_type, a.state, b.mode, b.granted
                FROM pg_locks w
                JOIN pg_class c ON c.oid = w.relation
                JOIN pg_stat_activity a ON a.pid = ANY(pg_blocking_pids(w.pid))
                LEFT JOIN pg_locks b ON b.pid = a.pid AND b.relation = w.relation
                WHERE c.relnamespace = to_regnamespace(%s) AND NOT w.granted
                  AND w.mode IN ('ShareUpdateExclusiveLock', 'AccessExclusiveLock')
            """, (folder.name,)):
                print(json.dumps(row, default=str), file=output, flush=True)
            stopped.wait(.05)


@contextmanager
def observe(folder):
    stop = Event()
    with connect_demo() as observer, ThreadPoolExecutor(1) as pool:
        watcher = pool.submit(watch_locks, observer, folder, stop)
        try:
            yield
        finally:
            stop.set()
            watcher.result()


def cleanup(admin, folder, retired):
    attempts = 0

    def drop():
        nonlocal attempts
        attempts += 1
        with admin.transaction():
            admin.execute("DROP TABLE orders, load_writes")
            if retired:
                admin.execute("DROP TABLE orders__old, __shadowswap_runs")
                admin.execute(sql.SQL("DROP FUNCTION {}()").format(
                    sql.Identifier(folder.name, f"shadowswap_retired_{retired}")
                ))
            admin.execute(sql.SQL("DROP SCHEMA {}").format(sql.Identifier(folder.name)))

    with observe(folder):
        try:
            retry_lock(drop)
        except errors.LockNotAvailable:
            # Traffic has drained. Give maintenance one more window to finish.
            sleep(2)
            retry_lock(drop)
    return attempts - 1


def trial(admin, folder, method):
    began = monotonic_ns()
    name = folder.name
    folder.mkdir()
    print(f"{name} copying {baseline.ROWS:,} rows", flush=True)
    size = estimate_extra_bytes(admin, "benchmark", "orders", "amount")
    check_space(size + size // 2, demo_free_bytes())
    retry_lock(lambda: baseline.copy_orders(admin, "benchmark", name, baseline.ROWS))
    search = sql.SQL("SET search_path TO {}").format(sql.Identifier(name))
    admin.execute(search)
    prepare_receipts(admin)
    # Give every freshly bulk-loaded copy the same maintenance before traffic.
    retry_lock(lambda: admin.execute("VACUUM ANALYZE orders"))
    original, = admin.execute("SELECT 'orders'::regclass::oid").fetchone()

    def migrate(conn, schema, origin, attempts):
        cli = [sys.executable, "-m", "shadowswap"]
        command = [*cli, "run", schema, "orders", "amount", "--throttle"]
        with (folder / "cli.log").open("x") as log:
            baseline.wait_until(origin + baseline.BEFORE * baseline.SECOND)
            while True:
                start = monotonic_ns()
                result = subprocess.run(command, stdout=log, stderr=subprocess.PIPE, text=True)
                end = monotonic_ns()
                attempts.append((start - origin, end - origin))
                print(result.stderr, file=log, end="", flush=True)
                if not result.returncode:
                    return end
                runs = run_history(conn, schema, "orders")
                if len(attempts) >= 3 or not can_resume(result.stderr.strip(), runs, original):
                    result.check_returncode()
                print(f"{schema} lock timeout, resuming {runs[0].run_id}", flush=True)
                sleep(1)
                command = [*cli, "resume", schema, "orders", str(runs[0].run_id), "--throttle"]

    attempts = []
    path = folder / "traffic.jsonl"
    with ExitStack() as stack, observe(folder):
        clients = [stack.enter_context(connect_demo()) for _ in range(baseline.WORKERS)]
        for client in clients:
            client.autocommit = True
            client.execute(search)
        output = stack.enter_context(path.open("x"))
        print(f"{name} scheduling {baseline.RATE} requests/s", flush=True)
        operation = baseline.rewrite if method == "alter" else migrate
        try:
            sent = baseline.traffic(admin, clients, name, output, attempts, operation=operation)
        except Exception as error:
            baseline.save(folder / "failure.json", dict(
                attempts_ns=attempts, error=type(error).__name__,
                sqlstate=getattr(error, "sqlstate", None),
            ))
            raise

    events = [json.loads(line) for line in path.read_text().splitlines()]
    report = summarize_trial(events, sent, attempts)
    report.update(method=method, run=name, rate=baseline.RATE, workers=len(clients),
                  rows=baseline.ROWS, original_oid=original)
    baseline.save(folder / "results.json", report)
    live, amount = admin.execute("SELECT tableoid, pg_typeof(amount)::text FROM orders LIMIT 1").fetchone()
    retired = None
    if method == "swap":
        run, = run_history(admin, name, "orders")
        retired, = admin.execute("SELECT 'orders__old'::regclass::oid").fetchone()
        if (run.phase, run.source_oid, run.shadow_oid, retired) != ("swapped", original, live, original):
            raise ValueError("Unexpected swap state. Retaining trial.")
    elif live != original:
        raise ValueError("Unexpected ALTER table identity. Retaining trial.")
    if amount != "bigint":
        raise ValueError("Column was not widened. Retaining trial.")
    writes = [e for e in events if e["action"] != "read" and e["status"] == "ok"]
    for e in writes:
        if (e["table_oid"] not in (original, live)
                or (e["finished_ns"] <= report["operation_start_ns"] and e["table_oid"] != original)
                or (e["dispatched_ns"] >= report["operation_end_ns"] and e["table_oid"] != live)):
            raise ValueError("Unexpected write destination. Retaining trial.")
    verified = baseline.verify(admin, events, folder / "receipts.csv")
    report.update(live_oid=live, verified_writes=verified, mismatches=0,
                  verified_s=(monotonic_ns() - began) / baseline.SECOND,
                  writes_on_live_oid=sum(e["table_oid"] == live for e in writes))
    baseline.save(folder / "results.json", report)
    if report["failed_requests"]:
        raise ValueError("Unresolved requests. Retaining trial.")
    report["cleanup_retries"] = cleanup(admin, folder, retired)
    report["total_s"] = (monotonic_ns() - began) / baseline.SECOND
    baseline.save(folder / "results.json", report)
    print(f"{name} verified {verified} writes, gap {report['no_completion_ms']:.2f} ms, "
          f"p99 {report['p99_during_ms']:.2f} ms, errors {dict(report['errors'])}, "
          f"operation {report['operation_ms']/1000:.2f} s, total {report['total_s']:.2f} s", flush=True)
    return report


def main():
    root = Path("runs") / f"e2e_{uuid4().hex[:12]}"
    root.mkdir(parents=True)
    print(root, flush=True)
    with connect_demo() as admin:
        admin.autocommit = True
        admin.execute("SET lock_timeout = '150ms'")
        results = dict(postgres=admin.info.parameter_status("server_version"),
                       source_before=retry_lock(lambda: baseline.check_source(admin)), trials=[])
        try:
            for pair in range(1, 4):
                for method in ("alter", "swap"):
                    folder = root / f"{root.name}_{pair}_{method}"
                    results["trials"].append(trial(admin, folder, method))
                    baseline.save(root / "results.json", results)
        finally:
            results["source_after"] = retry_lock(lambda: baseline.check_source(admin))
            baseline.save(root / "results.json", results)


if __name__ == "__main__":
    main()
