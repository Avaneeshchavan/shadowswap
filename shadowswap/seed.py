import psycopg

from shadowswap.db import connect_demo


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
    try:
        with connect_demo() as conn:
            conn.execute("SET LOCAL search_path TO public")
            inserted = seed_orders(conn, row_count=1_000_000)
    except psycopg.errors.DuplicateTable:
        raise SystemExit("public.orders already exists. No data was changed.") from None

    print(f"Created public.orders with {inserted:,} rows.")


if __name__ == "__main__":
    main()
