from collections.abc import Iterator
from contextlib import contextmanager

import psycopg

from shadowswap.db import connect_demo


LOCK_NAMESPACE = 0x53574150  # ASCII "SWAP". The second key is the table OID.


class MigrationInProgress(RuntimeError):
    """Another ShadowSwap session already holds this table's guard."""


@contextmanager
def migration_guard(schema: str, table: str, *, connect=connect_demo) -> Iterator[psycopg.Connection]:
    """Use the yielded session for the run. Closing it releases the guard."""
    # PostgreSQL lets a session reacquire its own lock. Give each run a fresh session.
    with connect() as conn:
        conn.autocommit = True
        row = conn.execute(
            """
            SELECT pg_catalog.pg_try_advisory_lock(%s, t.oid::integer)
            FROM pg_catalog.pg_class AS t
            JOIN pg_catalog.pg_namespace AS n ON n.oid = t.relnamespace
            WHERE n.nspname::text = %s AND t.relname::text = %s
              AND t.relkind = 'r' AND NOT t.relispartition
            """,
            (LOCK_NAMESPACE, schema, table),
        ).fetchone()
        if row is None:
            raise ValueError(f"Ordinary table {schema}.{table} not found")
        if not row[0]:
            raise MigrationInProgress(f"A migration is already running on {schema}.{table}")
        yield conn


def require_guard(conn: psycopg.Connection, source: str) -> None:
    """Recheck the guarded OID while a table lock keeps the name stable."""
    held = conn.execute(
        """
        SELECT 1 FROM pg_catalog.pg_locks
        WHERE pid = pg_backend_pid() AND locktype = 'advisory'
          AND classid = %s AND objid = %s::regclass AND objsubid = 2
          AND mode = 'ExclusiveLock' AND granted
        """,
        (LOCK_NAMESPACE, source),
    ).fetchone()
    if held is None:
        raise ValueError(f"This session does not hold the migration guard for {source}")
