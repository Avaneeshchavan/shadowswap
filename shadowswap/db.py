from pathlib import Path

import psycopg


def connect_demo(*, benchmark: bool = False) -> psycopg.Connection:
    """Connect to the local PostgreSQL instance in compose.yaml."""
    password_file = Path(__file__).resolve().parents[1] / ".postgres-password"
    try:
        return psycopg.connect(
            host="127.0.0.1",
            port=55432,
            dbname="shadowswap",
            options="-c search_path=benchmark" if benchmark else "-c search_path=public",
            user="postgres",
            password=password_file.read_text().strip(),
            connect_timeout=3,
        )
    except Exception as error:
        # Driver messages and traceback locals can both contain the password.
        # Raise outside the handler so the original exception isn't attached.
        category = type(error).__name__
    raise psycopg.OperationalError(
        f"Cannot connect to shadowswap at 127.0.0.1:55432 ({category}). "
        "Check the local PostgreSQL service and .postgres-password file."
    )
