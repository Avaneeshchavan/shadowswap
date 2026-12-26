import argparse
import json
import random
import time
from pathlib import Path
from typing import TextIO
from uuid import uuid4

import psycopg

from shadowswap.db import connect_demo


def update_order(conn, run_id, op, order_id):
    """Commit the one-cent increase and its receipt together."""
    with conn.transaction():
        row = conn.execute(
            "UPDATE orders SET amount = amount + 1 WHERE id = %s RETURNING id, amount",
            (order_id,),
        ).fetchone()
        if row is not None:
            conn.execute(
                "INSERT INTO load_writes (run_id, op, order_id, amount) VALUES (%s, %s, %s, %s)",
                (run_id, op, row[0], row[1]),
            )
    return row


def run_load(
    conn: psycopg.Connection, run_id: str, operations: int, output: TextIO
) -> tuple[int, int]:
    """Run traffic on a dedicated connection. Return error and missing-row counts."""
    # Each read stands alone. Only an update and its receipt share a transaction.
    conn.autocommit = True
    max_id = conn.execute("SELECT max(id) FROM orders").fetchone()[0]
    if max_id is None:
        raise ValueError("Seed orders before generating traffic.")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS load_writes (
            run_id text NOT NULL,
            op integer NOT NULL,
            order_id bigint NOT NULL,
            amount bigint NOT NULL,
            PRIMARY KEY (run_id, op)
        )
    """)

    errors = 0
    missing = 0
    for op in range(1, operations + 1):
        order_id = random.randint(1, max_id)
        action = "read" if op % 2 else "update"
        event = dict(op=op, action=action, order_id=order_id, started_at=time.time())
        start = time.perf_counter()
        try:
            if action == "read":
                row = conn.execute(
                    "SELECT id, amount FROM orders WHERE id = %s", (order_id,)
                ).fetchone()
            else:
                row = update_order(conn, run_id, op, order_id)
            if row is None:
                event.update(status="missing")
                missing += 1
            else:
                event.update(status="ok", amount=row[1])
        except psycopg.Error as exc:
            # Losing the connection during commit leaves the outcome unknown.
            status = "unknown" if conn.closed and action == "update" else "error"
            event.update(status=status, sqlstate=exc.sqlstate, error=str(exc).partition("\n")[0])
            errors += 1
        event["latency_ms"] = (time.perf_counter() - start) * 1000
        print(json.dumps(event), file=output, flush=True)
        if conn.closed:
            raise ConnectionError("Connection lost. Check load_writes before retrying.")
        time.sleep(0.01)
    return errors, missing


def main() -> None:
    parser = argparse.ArgumentParser(description="Alternate reads and one-cent order updates.")
    parser.add_argument("--operations", type=int, default=1000)
    parser.add_argument("--benchmark", action="store_true", help="use benchmark.orders")
    args = parser.parse_args()
    if args.operations < 1:
        parser.error("--operations must be positive")

    run_id = uuid4().hex
    path = Path("runs") / f"{run_id}.jsonl"
    path.parent.mkdir(exist_ok=True)
    print(f"Recording traffic in {path}", flush=True)
    with connect_demo(benchmark=args.benchmark) as conn, path.open("x") as output:
        errors, missing = run_load(conn, run_id, args.operations, output)
    print(f"Finished {args.operations} operations, {errors} database errors, {missing} missing rows.")


if __name__ == "__main__":
    main()
