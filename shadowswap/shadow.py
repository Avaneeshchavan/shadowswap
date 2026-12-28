import psycopg
from psycopg import pq, sql

from shadowswap.baseline import retry_lock
from shadowswap.disk import check_space, demo_free_bytes, estimate_extra_bytes
from shadowswap.guard import require_guard
from shadowswap.preflight import preflight
from shadowswap.state import record_shadow


def _detach_serial_default(conn, source, shadow, key):
    # LIKE creates a fresh identity sequence. A serial default, however,
    # still references the live sequence. Inspect the copied defaults.
    defaults = conn.execute(
        """
        SELECT a.attname, seq.oid = pg_get_serial_sequence(%s, %s)::regclass
        FROM pg_catalog.pg_attrdef AS def
        JOIN pg_catalog.pg_attribute AS a
          ON a.attrelid = def.adrelid AND a.attnum = def.adnum
        JOIN pg_catalog.pg_depend AS dep
          ON dep.classid = 'pg_catalog.pg_attrdef'::regclass AND dep.objid = def.oid
        JOIN pg_catalog.pg_class AS seq
          ON dep.refclassid = 'pg_catalog.pg_class'::regclass AND seq.oid = dep.refobjid
        WHERE def.adrelid = %s::regclass AND seq.relkind = 'S'
        """,
        (source.as_string(conn), key, shadow.as_string(conn)),
    ).fetchall()
    for column, owned_by_key in defaults:
        if column != key or not owned_by_key:
            raise ValueError(f"Unsupported sequence default on column {column}")
        conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} DROP DEFAULT").format(
            shadow, sql.Identifier(key)
        ))


def create_shadow(conn: psycopg.Connection, schema: str, table: str, column: str,
                  *, demo_volume: bool = True) -> str:
    """Create an empty copy on the migration session and widen its target column."""
    if not conn.autocommit or conn.info.transaction_status != pq.TransactionStatus.IDLE:
        raise ValueError("Create the shadow outside any existing transaction")
    name = f"{table}__shadow"
    if len(name.encode("utf-8")) > 63:
        raise ValueError("Shadow table name is too long for PostgreSQL")
    source = sql.Identifier(schema, table)
    shadow = sql.Identifier(schema, name)
    estimate = estimate_extra_bytes(conn, schema, table, column)
    check_space(estimate, demo_free_bytes() if demo_volume else None)

    def attempt():
        with conn.transaction():
            conn.execute("SET LOCAL lock_timeout = '150ms'")
            conn.execute(sql.SQL("LOCK TABLE ONLY {} IN ACCESS SHARE MODE").format(source))
            require_guard(conn, source.as_string(conn))
            key = preflight(conn, schema, table, column)
            retired = sql.Identifier(schema, table + "__old").as_string(conn)
            if conn.execute("SELECT to_regclass(%s)", (retired,)).fetchone()[0] is not None:
                raise ValueError(f"Retired table name {retired} is already in use")
            conn.execute(sql.SQL("CREATE TABLE {} (LIKE {} INCLUDING ALL)").format(shadow, source))
            _detach_serial_default(conn, source, shadow, key)
            conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} TYPE bigint").format(
                shadow, sql.Identifier(column)
            ))
            record_shadow(conn, schema, table, column, key, name)

    retry_lock(attempt)
    return name
