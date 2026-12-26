from pathlib import Path

import psycopg


def connect_demo() -> psycopg.Connection:
    """Connect to the local PostgreSQL instance in compose.yaml."""
    password_file = Path(__file__).resolve().parents[1] / ".postgres-password"
    return psycopg.connect(
        host="127.0.0.1",
        port=55432,
        dbname="shadowswap",
        user="postgres",
        password=password_file.read_text().strip(),
        connect_timeout=3,
    )
