"""The migration record lives in the source schema, alongside the shadow."""

from dataclasses import dataclass
from uuid import UUID

from psycopg import pq, sql
from psycopg.types.json import Jsonb

from shadowswap.guard import require_guard


@dataclass(frozen=True)
class Run:
    schema: str
    table: str
    run_id: UUID
    source_oid: int
    column: str
    key: str
    shadow: str
    shadow_oid: int
    phase: str
    last_key: int | None
    objects: tuple[tuple[int, str], ...]


def _runs(conn, schema):
    runs = sql.Identifier(schema, "__shadowswap_runs")
    (marker,) = conn.execute(
        "SELECT pg_catalog.obj_description(pg_catalog.to_regclass(%s), 'pg_class')",
        (runs.as_string(conn),),
    ).fetchone()
    if marker != "ShadowSwap migration state v1":
        raise ValueError(f"Missing or unrecognized migration state table in {schema}")
    return runs


def _read_runs(conn, schema, table, suffix, params):
    rows = conn.execute(sql.SQL("""
        SELECT run_id, source_oid, target_column, key_column, shadow_name,
               shadow_oid, phase, last_key, trigger_objects
        FROM {} WHERE source_name = %s {}
    """).format(_runs(conn, schema), suffix), params)
    return [Run(schema, table, *row[:-1], tuple(tuple(obj) for obj in row[-1] or ())) for row in rows]


def run_history(conn, schema, table) -> list[Run]:
    """List the active run first, then finished runs, without taking the guard."""
    order = sql.SQL("ORDER BY phase IN ('aborted', 'swapped'), run_id")
    return _read_runs(conn, schema, table, order, (table,))


def load_run(conn, schema, table, run_id=None) -> Run:
    """Look up the active run, or a specific run including a finished one."""
    if run_id is None:
        active = sql.SQL("AND phase NOT IN ('aborted', 'swapped')")
        runs = _read_runs(conn, schema, table, active, (table,))
    else:
        runs = _read_runs(conn, schema, table, sql.SQL("AND run_id = %s"), (table, run_id))
    if not runs:
        raise ValueError(f"No matching migration for {schema}.{table}")
    return runs[0]


def verify_tables(conn, run):
    """Call with both names locked. A matching name alone is insufficient."""
    source = sql.Identifier(run.schema, run.table)
    shadow = sql.Identifier(run.schema, run.shadow)
    identities = conn.execute(
        "SELECT %s::regclass::oid, %s::regclass::oid",
        (source.as_string(conn), shadow.as_string(conn)),
    ).fetchone()
    if run.shadow != run.table + "__shadow" or identities != (run.source_oid, run.shadow_oid):
        raise ValueError("Source or shadow identity changed. Refusing to continue.")


def change_phase(conn, run, phase, objects=None):
    updated = conn.execute(sql.SQL("""
        UPDATE {} SET phase = %s, trigger_objects = %s
        WHERE run_id = %s AND phase = %s
    """).format(_runs(conn, run.schema)), (
        phase, Jsonb(objects) if objects else None, run.run_id, run.phase,
    ))
    if updated.rowcount != 1:
        raise ValueError("Migration state changed. Refusing to continue.")


def save_progress(conn, run: Run, last_key: int):
    """Advance the checkpoint only inside the caller's copy transaction."""
    if conn.info.transaction_status != pq.TransactionStatus.INTRANS:
        raise ValueError("Save progress inside the copy transaction")
    if run.phase != "mirroring" or last_key is None:
        raise ValueError("Expected a mirror and a non-null copy checkpoint")
    require_guard(conn, sql.Identifier(run.schema, run.table).as_string(conn))
    verify_tables(conn, run)
    updated = conn.execute(sql.SQL("""
        UPDATE {} SET last_key = %s
        WHERE run_id = %s AND phase = 'mirroring'
          AND last_key IS NOT DISTINCT FROM %s::bigint
          AND (last_key IS NULL OR last_key < %s)
    """).format(_runs(conn, run.schema)), (last_key, run.run_id, run.last_key, last_key))
    if updated.rowcount != 1:
        raise ValueError("Stale or non-advancing copy checkpoint")


def record_shadow(conn, schema, table, column, key, shadow):
    """Called inside CREATE TABLE's transaction, before releasing the source lock."""
    runs = sql.Identifier(schema, "__shadowswap_runs")
    (existing,) = conn.execute(
        "SELECT to_regclass(%s)", (runs.as_string(conn),)
    ).fetchone()
    if existing is None:
        conn.execute(sql.SQL("""
            CREATE TABLE {} (
                run_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                source_name text NOT NULL,
                source_oid oid NOT NULL,
                target_column text NOT NULL,
                key_column text NOT NULL,
                shadow_name text NOT NULL,
                shadow_oid oid NOT NULL,
                phase text NOT NULL CHECK (
                    phase IN ('shadow_ready', 'mirroring', 'detached', 'aborted', 'swapped')
                ),
                trigger_objects jsonb,
                last_key bigint,
                CHECK ((phase = 'mirroring') = (trigger_objects IS NOT NULL))
            )
        """).format(runs))
        for field in ("source_name", "source_oid"):
            conn.execute(sql.SQL("""
                CREATE UNIQUE INDEX ON {} ({}) WHERE phase NOT IN ('aborted', 'swapped')
            """).format(runs, sql.Identifier(field)))
        conn.execute(sql.SQL("COMMENT ON TABLE {} IS 'ShadowSwap migration state v1'").format(runs))

    conn.execute(sql.SQL("""
        INSERT INTO {} (source_name, source_oid, target_column, key_column,
                        shadow_name, shadow_oid, phase)
        VALUES (%s, %s::regclass, %s, %s, %s, %s::regclass, 'shadow_ready')
    """).format(_runs(conn, schema)), (
        table, sql.Identifier(schema, table).as_string(conn), column, key,
        shadow, sql.Identifier(schema, shadow).as_string(conn),
    ))
