"""Measure only backfill under the baseline workload on a disposable 10M copy."""

import argparse
import json
from contextlib import ExitStack
from math import ceil
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

from psycopg import sql

from shadowswap import baseline
from shadowswap.backfill import backfill
from shadowswap.baseline import retry_lock
from shadowswap.db import connect_demo
from shadowswap.disk import check_space, demo_free_bytes, estimate_extra_bytes
from shadowswap.guard import migration_guard
from shadowswap.load import prepare_receipts
from shadowswap.recovery import abort, resume
from shadowswap.shadow import create_shadow
from shadowswap.state import load_run


BATCH_SIZE = 5000


def compare_orders(conn):
    """Both sides of this full join use the same statement snapshot."""
    row = conn.execute("""
        SELECT count(l.id), count(s.id),
               count(*) FILTER (WHERE s.id IS NULL),
               count(*) FILTER (WHERE l.id IS NULL),
               count(*) FILTER (WHERE l.id IS NOT NULL AND s.id IS NOT NULL
                                  AND l.amount IS DISTINCT FROM s.amount)
        FROM orders l FULL JOIN orders__shadow s USING (id)
    """).fetchone()
    return dict(zip(("live_rows", "shadow_rows", "missing", "extra", "different"), row))


def control_window(report):
    """Use the same scheduled arrivals in both windows, including boundary requests."""
    if (report["rate"], report["workers"]) != (baseline.RATE, baseline.WORKERS):
        raise ValueError("Control and backfill must use the same workload")
    start, end = report["backfill_start_ns"], report["backfill_end_ns"]
    if not 0 < start < end:
        raise ValueError("Invalid backfill timing")
    return start, end


def measure(owner, run, folder, search, window=None, *, throttle=False):
    batches = []
    timing = []

    def operation(conn, schema, origin, attempts):
        if window is not None:
            # The scheduler continues sending requests until this deadline plus cooldown.
            attempts.append(window)
            return origin + window[1]
        baseline.wait_until(origin + baseline.BEFORE * baseline.SECOND)
        start = monotonic_ns()
        for batch in backfill(conn, run, BATCH_SIZE, throttle=throttle):
            batches.append(batch)
            if len(batches) % 500 == 0:
                print(f"Committed {len(batches):,} batches through ID {batch.last_key:,}", flush=True)
        end = monotonic_ns()
        attempts.append((start - origin, end - origin))
        return end

    path = folder / "traffic.jsonl"
    with ExitStack() as stack:
        clients = [stack.enter_context(connect_demo()) for _ in range(baseline.WORKERS)]
        for client in clients:
            client.autocommit = True
            client.execute(search)
        output = stack.enter_context(path.open("x"))
        sent = baseline.traffic(owner, clients, run.schema, output, timing, operation=operation)

    events = [json.loads(line) for line in path.read_text().splitlines()]
    if sorted(e["op"] for e in events) != list(range(1, sent + 1)):
        raise ValueError("Incomplete schedule. Retaining trial.")
    start, end = timing[0]
    kind = "control" if window else "backfill"
    report = baseline.summarize(events, start, end, operation=kind)
    if any(set(report[k]) != {"before", "during", "after"} for k in ("scheduled", "queued")):
        raise ValueError("Traffic did not span the measurement. Retaining trial.")
    during = [e for e in events if start <= e["scheduled_ns"] < end]
    latencies = sorted(e["latency_ms"] for e in during)
    report.update(
        rate=baseline.RATE, workers=len(clients),
        slowest_during=max(during, key=lambda e: e["latency_ms"]),
        p99_during_ms=latencies[ceil(0.99 * len(latencies)) - 1],
    )
    if window:
        return events, report
    scanned = sum(b.scanned for b in batches)
    inserted = sum(b.inserted for b in batches)
    seconds = (end - start) / baseline.SECOND
    report.update(
        batch_size=BATCH_SIZE, batches=len(batches),
        throttle=throttle, pauses=sum(b.pause_ms > 0 for b in batches),
        requested_pause_ms=sum(b.pause_ms for b in batches),
        retries=sum(b.retries for b in batches), scanned=scanned, inserted=inserted,
        scanned_per_second=scanned / seconds, inserted_per_second=inserted / seconds,
        last_key=batches[-1].last_key, through_key=batches[0].through_key,
    )
    return events, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--control-for", type=Path, metavar="RESULTS_JSON",
                      help="repeat the schedule on another mirrored copy without backfill")
    mode.add_argument("--throttle", action="store_true", help="enable batch-based throttling")
    args = parser.parse_args()
    reference = json.loads(args.control_for.read_text()) if args.control_for else None
    window = control_window(reference) if reference is not None else None
    name = ("control_" if window else "backfill_") + uuid4().hex[:12]
    folder = Path("runs") / name
    folder.mkdir(parents=True)
    print(f"Saving results under {folder}", flush=True)
    search = sql.SQL("SET search_path TO {}").format(sql.Identifier(name))
    with connect_demo() as admin:
        admin.autocommit = True
        admin.execute("SET lock_timeout = '150ms'")
        before = retry_lock(lambda: baseline.check_source(admin))
        # Budget one fresh seed copy in addition to the normal migration estimate.
        estimate = estimate_extra_bytes(admin, "benchmark", "orders", "amount")
        check_space(estimate + estimate // 2, demo_free_bytes())
        print(f"Copying {baseline.ROWS:,} seed rows into {name}", flush=True)
        retry_lock(lambda: baseline.copy_orders(admin, "benchmark", name, baseline.ROWS))
        admin.execute(search)
        prepare_receipts(admin)
        retry_lock(lambda: admin.execute("ANALYZE orders"))
        with migration_guard(name, "orders") as owner:
            create_shadow(owner, name, "orders", "amount")
            run = resume(owner, load_run(owner, name, "orders"))
            print(f"Scheduling {baseline.RATE} requests/s with triggers active", flush=True)
            events, result = measure(owner, run, folder, search, window, throttle=args.throttle)
            result.update(run=name, postgres=admin.info.parameter_status("server_version"),
                          source_before=before)
            baseline.save(folder / "results.json", result)
            print(f"App p99 during {('control' if window else 'copy')}: "
                  f"{result['p99_during_ms']:.2f} ms", flush=True)
            print("Traffic drained. Checking results.", flush=True)
            result["verified_writes"] = baseline.verify(admin, events, folder / "receipts.csv")
            current = load_run(owner, name, "orders")
            if window:
                # The control shadow contains only trigger writes. No seed rows were copied.
                result["control_for"] = reference["run"]
                failed = current != run or result["scheduled"] != reference["scheduled"]
            else:
                comparison = retry_lock(lambda: compare_orders(admin))
                result["comparison"] = comparison
                failed = (current.last_key != result["last_key"]
                          or any(comparison[k] for k in ("missing", "extra", "different")))
            result["source_after"] = retry_lock(lambda: baseline.check_source(admin))
            baseline.save(folder / "results.json", result)
            if failed or result["errors"]:
                raise ValueError("Trial failed. Retaining the schema and results for inspection.")
            abort(owner, current)

        def cleanup():
            with admin.transaction():
                admin.execute("DROP TABLE orders, load_writes, __shadowswap_runs")
                admin.execute(sql.SQL("DROP SCHEMA {}").format(sql.Identifier(name)))

        retry_lock(cleanup)
        print(f"Verified and removed {name}. See {folder / 'results.json'}")


if __name__ == "__main__":
    main()
