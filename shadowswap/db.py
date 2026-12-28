import os
from pathlib import Path

import psycopg


def project_dir() -> Path:
    """An installed command uses the caller's Compose directory."""
    root = Path(__file__).resolve().parents[1]
    return root if (root / "compose.yaml").is_file() else Path.cwd()


def demo_env() -> dict[str, str]:
    """Keep demo and benchmark subprocesses on their own database."""
    return {k: v for k, v in os.environ.items() if k != "SHADOWSWAP_DSN"}


def connect_target() -> psycopg.Connection:
    """Only the migration CLI accepts a custom database."""
    if "SHADOWSWAP_DSN" not in os.environ:
        return connect_demo()
    # Empty conninfo would silently use libpq defaults. Keep the value out
    # of frame locals and discard driver errors that may quote it.
    try:
        if os.environ["SHADOWSWAP_DSN"].strip():
            return psycopg.connect(os.environ["SHADOWSWAP_DSN"], connect_timeout=3)
    except Exception:
        pass
    raise psycopg.OperationalError("Cannot connect using SHADOWSWAP_DSN.")


def connect_demo(*, benchmark: bool = False) -> psycopg.Connection:
    """Connect to the local PostgreSQL instance in compose.yaml."""
    password_file = Path(os.environ.get("SHADOWSWAP_DEMO_SECRET",
                                       project_dir() / ".postgres-password"))
    port = os.environ.get("SHADOWSWAP_DEMO_PORT", "55432")
    try:
        return psycopg.connect(
            host="127.0.0.1",
            port=port,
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
        f"Cannot connect to shadowswap at 127.0.0.1:{port} ({category}). "
        "Check the local PostgreSQL service and .postgres-password file."
    )
