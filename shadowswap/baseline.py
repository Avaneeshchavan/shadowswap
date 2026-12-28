"""Measure a plain integer-to-bigint rewrite on disposable copies of the demo."""

import csv
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import count, pairwise
from pathlib import Path
from queue import SimpleQueue
from threading import Lock
from time import monotonic_ns, sleep, time
from uuid import uuid4

from psycopg import errors, sql

from shadowswap.db import connect_demo
from shadowswap.load import OrderClient, prepare_receipts, request_errors


ROWS = 10_000_000
WORKERS = 4
RATE = 100
BEFORE = AFTER = 10
SECOND = 1_000_000_000


def retry_lock(operation, *, retry_deadlocks=False):
    """Retry whole operations after rollback. Only backfill opts into deadlock retries."""
    retryable = (errors.LockNotAvailable,)
    if retry_deadlocks:
        retryable += (errors.DeadlockDetected,)
    for attempt in range(10):
        try:
            return operation()
        except retryable:
            if attempt == 9:
                raise
            sleep(min(0.2 * 2**attempt, 1.0))


def copy_orders(conn, source, target, expected):
    """Copy the seed, its primary key and its identity definition in one transaction."""
    table = sql.Identifier(target, "orders")
    with conn.transaction():
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(target)))
        conn.execute(sql.SQL("CREATE TABLE {} (LIKE {} INCLUDING ALL)").format(
            table, sql.Identifier(source, "orders")
        ))
        copied = conn.execute(sql.SQL(
            "INSERT INTO {} (id, amount) OVERRIDING SYSTEM VALUE SELECT id, amount FROM {}"
        ).format(table, sql.Identifier(source, "orders")))
        if copied.rowcount != expected:
            raise ValueError("Unexpected seed size. Discarding this copy.")
        # Explicit IDs did not advance the copy's independent identity sequence.
        conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN id RESTART WITH {}").format(
            table, sql.Literal(expected + 1)
        ))


def timed_request(send, origin, due, queued):
    """Use one monotonic clock for the schedule, dispatch, responses and ALTER."""
    started = monotonic_ns()
    event = send()
    finished = monotonic_ns()
    event.update(
        scheduled_ns=due - origin, queued_ns=queued - origin,
        dispatched_ns=started - origin, finished_ns=finished - origin,
        wait_ms=(started - due) / 1e6,
        service_ms=(finished - started) / 1e6,
        latency_ms=(finished - due) / 1e6,
    )
    return event


def summarize(events, start, end, *, operation="alter"):
    def phase(t):
        if t < start:
            return "before"
        return "during" if t < end else "after"

    completed = sorted(e["finished_ns"] for e in events)
    left, right = max(pairwise(completed), key=lambda gap: gap[1] - gap[0])
    failures = Counter(err.get("sqlstate") or err["status"]
                       for event in events for err in request_errors(event))
    failures.update("missing" for event in events if event["status"] == "missing")
    return {
        f"{operation}_start_ns": start,
        f"{operation}_end_ns": end,
        f"{operation}_ms": (end - start) / 1e6,
        "slowest": max(events, key=lambda e: e["latency_ms"]),
        "gap_start_ns": left,
        "gap_end_ns": right,
        "no_completion_ms": (right - left) / 1e6,
        "requests": len(events),
        "scheduled": Counter(phase(e["scheduled_ns"]) for e in events),
        "queued": Counter(phase(e["queued_ns"]) for e in events),
        "completed": Counter(phase(t) for t in completed),
        "errors": failures,
    }


def wait_until(deadline):
    remaining = (deadline - monotonic_ns()) / SECOND
    if remaining > 0:
        sleep(remaining)


def rewrite(admin, schema, origin, attempts, *, column="amount"):
    """Only the ALTER round trip, including its implicit commit, is timed."""
    statement = sql.SQL("ALTER TABLE {} ALTER COLUMN {} TYPE bigint").format(
        sql.Identifier(schema, "orders"), sql.Identifier(column)
    )
    if column == "id":
        # LIKE INCLUDING ALL can retain the copied identity's old integer ceiling.
        statement += sql.SQL(", ALTER COLUMN id SET NO MAXVALUE")

    def attempt():
        start = monotonic_ns()
        try:
            admin.execute(statement)
        finally:
            end = monotonic_ns()
            attempts.append([start - origin, end - origin])
        return end

    wait_until(origin + BEFORE * SECOND)
    return retry_lock(attempt)


def traffic(admin, clients, run_id, output, attempts, *, operation=rewrite):
    # A blocked connection cannot slow the producer. Each worker has a FIFO.
    queues = [SimpleQueue() for _ in clients]
    log_lock = Lock()
    origin = monotonic_ns() + SECOND // 4
    wall = time() + (origin - monotonic_ns()) / SECOND

    def consume(index):
        client = OrderClient(clients[index], run_id, ROWS)
        for op, due, queued in iter(queues[index].get, None):
            event = timed_request(lambda: client.send(op), origin, due, queued)
            event.update(worker=index + 1, workers=len(clients), schema=run_id,
                         scheduled_at=wall + event["scheduled_ns"] / SECOND,
                         completed_at=wall + event["finished_ns"] / SECOND)
            with log_lock:
                print(json.dumps(event), file=output, flush=True)
            if client.conn.closed:
                raise ConnectionError("Worker disconnected. Discard this trial.")

    with ThreadPoolExecutor(max_workers=len(clients) + 1) as pool:
        jobs = [pool.submit(consume, i) for i in range(len(clients))]
        action = pool.submit(operation, admin, run_id, origin, attempts)
        try:
            for index in count():
                due = origin + index * SECOND // RATE
                if action.done() and due >= action.result() + AFTER * SECOND:
                    break
                for job in jobs:
                    if job.done():
                        job.result()
                wait_until(due)
                queues[index % len(queues)].put((index + 1, due, monotonic_ns()))
        finally:
            for queue in queues:
                queue.put(None)
        for job in jobs:
            job.result()
    return index


def check_source(admin):
    seed = admin.execute("""
        SELECT count(*), min(id), max(id),
               count(*) FILTER (WHERE amount IS DISTINCT FROM id::bigint * 10)
        FROM benchmark.orders
    """).fetchone()
    identity = admin.execute("""
        SELECT last_value, is_called FROM benchmark.orders_id_seq
    """).fetchone()
    types = admin.execute("""
        SELECT pg_typeof(id)::text, pg_typeof(amount)::text FROM benchmark.orders LIMIT 1
    """).fetchone()
    if seed != (ROWS, 1, ROWS, 0) or identity != (ROWS, True) or types != ("integer", "integer"):
        raise ValueError("Expected the untouched 10M benchmark seed. No trial will start.")
    return dict(rows=seed[0], incorrect=seed[3], last_id=identity[0], types=list(types))


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def save_summary(folder, trials):
    with (folder / "summary.csv").open("w", newline="") as output:
        writer = csv.writer(output)
        writer.writerow([
            "run", "rate_per_second", "workers", "requests", "queued_before",
            "queued_during", "queued_after", "alter_ms", "slowest_ms",
            "no_completion_ms", "errors", "verified_writes",
        ])
        for report in trials:
            writer.writerow([
                report["run"], report["rate"], report["workers"], report["requests"],
                *(report["queued"].get(phase, 0) for phase in ("before", "during", "after")),
                report["alter_ms"], report["slowest"]["latency_ms"],
                report["no_completion_ms"], sum(report["errors"].values()),
                report["verified_writes"],
            ])


def verify(admin, events, receipts_path, *, seed_rows=ROWS):
    receipts = admin.execute("""
        SELECT op, action, order_id, amount FROM load_writes ORDER BY op
    """).fetchall()
    with receipts_path.open("x", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["op", "action", "order_id", "amount"])
        writer.writerows(receipts)
    expected = sorted(
        (e["op"], e["action"], e["order_id"], e["amount"])
        for e in events if e["status"] == "ok" and e["action"] != "read"
    )
    if receipts != expected:
        raise ValueError("Client confirmations and server receipts differ. Retaining trial.")
    # Only the original contiguous keys receive one-cent increments.
    row_count, wrong = admin.execute("""
        WITH increments AS (
            SELECT order_id, count(*) AS n FROM load_writes
            WHERE action = 'update' GROUP BY order_id
        )
        SELECT count(*), count(*) FILTER (
            WHERE o.amount IS DISTINCT FROM o.id::bigint * 10 + coalesce(i.n, 0)
        )
        FROM orders o LEFT JOIN increments i ON i.order_id = o.id
        WHERE o.id BETWEEN 1 AND %s
    """, (seed_rows,)).fetchone()
    extra = dict(admin.execute(
        "SELECT id, amount FROM orders WHERE id > %s OR id < 1", (seed_rows,)
    ))
    remaining = {}
    for _, action, key, amount in receipts:
        if action == "insert":
            remaining[key] = amount
        elif action == "delete" and remaining.pop(key, None) != amount:
            raise ValueError("Unmatched delete receipt. Retaining trial.")
    if row_count != seed_rows or wrong or extra != remaining:
        raise ValueError("Trial contents do not match receipts. Retaining trial.")
    return len(receipts)


def trial(admin, folder, number):
    name = f"{folder.name}_{number}"
    path = folder / f"{name}.jsonl"
    search = sql.SQL("SET search_path TO {}").format(sql.Identifier(name))
    print(f"Trial {number}: copying {ROWS:,} orders into {name}", flush=True)
    retry_lock(lambda: copy_orders(admin, "benchmark", name, ROWS))
    admin.execute(search)
    prepare_receipts(admin)
    admin.execute("ANALYZE orders")
    with ExitStack() as stack:
        clients = [stack.enter_context(connect_demo()) for _ in range(WORKERS)]
        for client in clients:
            client.autocommit = True
            client.execute(search)
        output = stack.enter_context(path.open("x"))
        marker = path.with_suffix(".active")
        marker.touch()
        stack.callback(marker.unlink, missing_ok=True)
        print(f"Trial {number}: scheduling {RATE} requests/s", flush=True)
        attempts = []
        try:
            sent = traffic(admin, clients, name, output, attempts)
        except Exception as exc:
            save(path.with_suffix(".json"), dict(run=name, attempts_ns=attempts,
                 error=str(exc), sqlstate=getattr(exc, "sqlstate", None)))
            raise

    events = [json.loads(line) for line in path.read_text().splitlines()]
    report = summarize(events, *attempts[-1])
    report.update(run=name, attempts_ns=attempts, rate=RATE, workers=WORKERS,
                  sql="ALTER TABLE orders ALTER COLUMN amount TYPE bigint")
    save(path.with_suffix(".json"), report)
    if sorted(e["op"] for e in events) != list(range(1, sent + 1)):
        raise ValueError("Incomplete schedule. Retaining trial.")
    if any(set(report[key]) != {"before", "during", "after"} for key in ("scheduled", "queued")):
        raise ValueError("Traffic did not span the rewrite. Retaining trial.")
    report["verified_writes"] = verify(admin, events, path.with_suffix(".csv"))
    save(path.with_suffix(".json"), report)
    # Only remove the objects in this trial's new schema after verification.
    with admin.transaction():
        admin.execute(sql.SQL("DROP TABLE {}, {}").format(
            sql.Identifier(name, "load_writes"), sql.Identifier(name, "orders")
        ))
        admin.execute(sql.SQL("DROP SCHEMA {}").format(sql.Identifier(name)))
    print(f"Trial {number}: ALTER {report['alter_ms']:.1f} ms, "
          f"gap {report['no_completion_ms']:.1f} ms, errors {dict(report['errors'])}", flush=True)
    return report


def main():
    folder = Path("runs") / f"baseline_{uuid4().hex[:12]}"
    folder.mkdir(parents=True)
    print(f"Saving results under {folder}", flush=True)
    with connect_demo() as admin:
        admin.autocommit = True
        admin.execute("SET lock_timeout = '150ms'")
        results = {
            "postgres": admin.info.parameter_status("server_version"),
            "source_before": retry_lock(lambda: check_source(admin)),
            "trials": [],
        }
        try:
            for number in range(1, 4):
                results["trials"].append(trial(admin, folder, number))
                save(folder / "results.json", results)
                save_summary(folder, results["trials"])
        finally:
            try:
                results["source_after"] = retry_lock(lambda: check_source(admin))
            except Exception as exc:
                results["source_check_error"] = str(exc)
            save(folder / "results.json", results)
        if "source_check_error" in results:
            raise RuntimeError(results["source_check_error"])


if __name__ == "__main__":
    main()
