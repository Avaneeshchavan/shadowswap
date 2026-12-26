import argparse

import psycopg

from shadowswap.db import connect_demo


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create a fresh orders table.")
    parser.add_argument("--rows", type=int, default=1_000_000, help="default: 1000000")
    parser.add_argument("--benchmark", action="store_true", help="use benchmark.orders")
    args = parser.parse_args(argv)
    # The largest generated amount (10 cents per row number) must fit an integer.
    if not 1 <= args.rows <= 2_147_483_647 // 10:
        parser.error("--rows must be between 1 and 214748364")
    return args


def seed_orders(conn: psycopg.Connection, row_count: int) -> int:
    """Create a new orders table and return the number of rows inserted."""
    conn.execute("""
        CREATE TABLE orders (
            id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            amount integer NOT NULL
        )
    """)
    result = conn.execute(
        """
        INSERT INTO orders (amount)
        SELECT n * 10
        FROM generate_series(1, %s) AS numbers(n)
        ORDER BY n
        """,
        (row_count,),
    )
    return result.rowcount


def main() -> None:
    args = parse_args()
    table = "benchmark.orders" if args.benchmark else "public.orders"
    try:
        with connect_demo(benchmark=args.benchmark) as conn:
            if args.benchmark:
                conn.execute("CREATE SCHEMA IF NOT EXISTS benchmark")
            inserted = seed_orders(conn, row_count=args.rows)
    except psycopg.errors.DuplicateTable:
        raise SystemExit(f"{table} already exists. No data was changed.") from None

    print(f"Created {table} with {inserted:,} rows.")


if __name__ == "__main__":
    main()
