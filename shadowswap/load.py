import argparse
import json
import random
import signal
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from itertools import count, cycle
from pathlib import Path
from threading import Event, Lock
from typing import TextIO
from uuid import uuid4

import psycopg

from shadowswap.db import connect_demo


WRITES = {
    "update": "UPDATE orders SET amount = amount + 1 WHERE id = %s RETURNING id, amount, tableoid",
    "insert": "INSERT INTO orders (amount) VALUES (%s) RETURNING id, amount, tableoid",
    "delete": "DELETE FROM orders WHERE id = %s RETURNING id, amount, tableoid",
}


def prepare_receipts(conn):
    """Set up the log once, before starting any workers."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS load_writes (
            run_id text NOT NULL,
            op bigint NOT NULL,
            action text NOT NULL,
            order_id bigint NOT NULL,
            amount bigint NOT NULL,
            PRIMARY KEY (run_id, op)
        )
    """)
    # The original demo logged only updates. Preserve its receipts.
    columns = conn.execute("SELECT * FROM load_writes LIMIT 0").description
    if "action" not in {col.name for col in columns}:
        conn.execute("ALTER TABLE load_writes ADD COLUMN action text NOT NULL DEFAULT 'update'")


def write_order(conn, run_id, op, action, value, *, prepare=None):
    with conn.transaction():
        row = conn.execute(WRITES[action], (value,), prepare=prepare).fetchone()
        if row is not None:
            conn.execute(
                """INSERT INTO load_writes (run_id, op, action, order_id, amount)
                   VALUES (%s, %s, %s, %s, %s)""",
                (run_id, op, action, row[0], row[1]),
            )
    return row


def request(conn, run_id, op, action, order_id):
    event = dict(op=op, action=action, order_id=order_id, started_at=time.time())
    start = time.perf_counter()
    value = random.randint(1, 10_000) if action == "insert" else order_id
    standalone = conn.autocommit and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    for attempt in range(2):
        # Only the second execution bypasses the stale prepared statement.
        prepare = None if attempt == 0 else False
        try:
            if action == "read":
                row = conn.execute(
                    "SELECT id, amount FROM orders WHERE id = %s", (value,), prepare=prepare
                ).fetchone()
            else:
                row = write_order(conn, run_id, op, action, value, prepare=prepare)
        except psycopg.Error as exc:
            status = "unknown" if conn.closed and action != "read" else "error"
            error = dict(status=status, sqlstate=exc.sqlstate, error=str(exc).partition("\n")[0])
            if (attempt == 0 and standalone and not conn.closed
                    and exc.sqlstate == "0A000" and exc.diag.source_function == "RevalidateCachedQuery"
                    and exc.diag.message_primary == "cached plan must not change result type"
                    and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE):
                event["retry_error"] = error
                continue
            event.update(error)
            break
        if row is None:
            event.update(status="missing")
        else:
            event.update(status="ok", order_id=row[0], amount=row[1])
            if action != "read":
                event["table_oid"] = row[2]
        break
    event["latency_ms"] = (time.perf_counter() - start) * 1000
    return event


def request_errors(event):
    """Keep the first failure even when the logical request eventually succeeds."""
    if "retry_error" in event:
        yield event["retry_error"]
    if event["status"] in ("error", "unknown"):
        yield event


class OrderClient:
    """One connection's mix of queries, shared by the demo and the benchmark."""

    def __init__(self, conn, run_id, max_id):
        self.conn = conn
        self.run_id = run_id
        self.max_id = max_id
        self.actions = cycle(("read", "update", "insert", "delete"))
        self.inserted_id = None

    def send(self, op):
        action = next(self.actions)
        if action == "delete" and self.inserted_id is None:
            # A failed insert must never lead to deleting a seeded row.
            action = "read"
        order_id = self.inserted_id if action == "delete" else None
        if action in ("read", "update"):
            order_id = random.randint(1, self.max_id)
        event = request(self.conn, self.run_id, op, action, order_id)
        if action == "insert" and event["status"] == "ok":
            self.inserted_id = event["order_id"]
        elif action == "delete":
            self.inserted_id = None
        return event


def run_load(
    connections: list[psycopg.Connection], run_id: str, operations: int | None,
    output: TextIO, stop: Event | None = None,
) -> tuple[int, int]:
    """Run until the total request limit or the stop signal, whichever comes first."""
    stop = stop or Event()
    workers = len(connections)
    for conn in connections:
        conn.autocommit = True
    first = connections[0]
    schema, max_id = first.execute("SELECT current_schema(), max(id) FROM orders").fetchone()
    if max_id is None:
        raise ValueError("Seed orders before generating traffic.")
    prepare_receipts(first)
    # A previous run may have stopped between insert and delete. Only sample
    # the original ID range, below the first generated workload order.
    first_insert = first.execute(
        "SELECT min(order_id) FROM load_writes WHERE action = 'insert'"
    ).fetchone()[0]
    if first_insert is not None:
        max_id = min(max_id, first_insert - 1)
    log_lock = Lock()

    def worker(number, conn):
        errors = missing = 0
        client = OrderClient(conn, run_id, max_id)
        # With three workers the first owns 1,4,7,... and the second 2,5,8,...
        for op in count(number, workers):
            if stop.is_set() or (operations is not None and op > operations):
                break
            event = client.send(op)
            errors += sum(1 for _ in request_errors(event))
            missing += event["status"] == "missing"
            event.update(worker=number, workers=workers, schema=schema)
            with log_lock:
                print(json.dumps(event), file=output, flush=True)
            if conn.closed:
                raise ConnectionError("Connection lost. Check load_writes before retrying.")
            stop.wait(0.01)
        return errors, missing

    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(worker, n, conn) for n, conn in enumerate(connections, 1)]
        try:
            results = [job.result() for job in as_completed(jobs)]
        finally:
            stop.set()
    return sum(e for e, _ in results), sum(m for _, m in results)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run traffic until Ctrl+C or an operation limit.")
    parser.add_argument("--operations", type=int, help="total across all workers")
    parser.add_argument("--workers", type=int, default=4, help="database connections (default 4)")
    parser.add_argument("--benchmark", action="store_true", help="use benchmark.orders")
    args = parser.parse_args()
    if args.operations is not None and args.operations < 1:
        parser.error("--operations must be positive")
    if args.workers < 1:
        parser.error("--workers must be positive")

    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    run_id = uuid4().hex
    path = Path("runs") / f"{run_id}.jsonl"
    path.parent.mkdir(exist_ok=True)
    with ExitStack() as stack:
        connections = [
            stack.enter_context(connect_demo(benchmark=args.benchmark))
            for _ in range(args.workers)
        ]
        with path.open("x") as output:
            active = path.with_suffix(".active")
            active.touch(exist_ok=False)
            stack.callback(active.unlink, missing_ok=True)
            print(f"Recording {args.workers} workers in {path}. Ctrl+C stops traffic.", flush=True)
            errors, missing = run_load(connections, run_id, args.operations, output, stop)
    print(f"Stopped with {errors} database errors, {missing} missing rows.")


if __name__ == "__main__":
    main()
