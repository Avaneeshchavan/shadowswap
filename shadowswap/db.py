from pathlib import Path

import psycopg


def connect_demo(*, benchmark: bool = False) -> psycopg.Connection:
    """Connect to the local PostgreSQL instance in compose.yaml."""
    password_file = Path(__file__).resolve().parents[1] / ".postgres-password"
    return psycopg.connect(
        host="127.0.0.1",
        port=55432,
        dbname="shadowswap",
        options="-c search_path=benchmark" if benchmark else "-c search_path=public",
        user="postgres",
        password=password_file.read_text().strip(),
        connect_timeout=3,
    )
