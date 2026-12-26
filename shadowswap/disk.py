"""Read-only space estimate for the local ShadowSwap demo."""

import argparse
import subprocess
from pathlib import Path

import psycopg

from shadowswap.baseline import retry_lock
from shadowswap.db import connect_demo
from shadowswap.preflight import preflight


def estimate_extra_bytes(conn: psycopg.Connection, schema: str, table: str, column: str) -> int:
    """Budget one copy of the table and indexes plus the same amount for overhead."""
    def measure():
        # Release size-query locks and restore the timeout before retrying or prompting.
        with conn.transaction(force_rollback=True):
            conn.execute("SET LOCAL lock_timeout = '150ms'")
            preflight(conn, schema, table, column)
            (size,) = conn.execute(
                """
                SELECT pg_catalog.pg_total_relation_size(
                    (quote_ident(%s) || '.' || quote_ident(%s))::regclass
                )
                """,
                (schema, table),
            ).fetchone()
            if size is None:
                raise ValueError(f"Could not size {schema}.{table}")
            return 2 * size

    return retry_lock(measure)


def demo_free_bytes() -> int | None:
    """Read the Compose data volume inside the database container."""
    try:
        output = subprocess.check_output(
            ["docker", "compose", "exec", "-T", "db", "df", "-B1",
             "--output=avail", "/var/lib/postgresql/data"],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        header, available = output.split()
        return int(available) if header == b"Avail" else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def check_space(estimated_bytes: int, free_bytes: int | None) -> None:
    print(f"Estimated extra space is {estimated_bytes:,} bytes ({estimated_bytes / 2**20:,.2f} MiB).")
    if free_bytes is not None:
        if free_bytes < estimated_bytes:
            raise ValueError("Insufficient free space for the estimate.")
        return

    try:
        reply = input("Free space is unknown. Type yes to confirm or press Enter to stop. ")
    except (EOFError, OSError):
        reply = ""
    if reply.strip().lower() != "yes":
        raise ValueError("Free space is unknown and the estimate was not confirmed.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", action="store_true", help="check benchmark.orders")
    args = parser.parse_args()
    schema = "benchmark" if args.benchmark else "public"
    try:
        with connect_demo() as conn:
            estimate = estimate_extra_bytes(conn, schema, "orders", "amount")
        check_space(estimate, demo_free_bytes())
    except (ValueError, psycopg.Error) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
