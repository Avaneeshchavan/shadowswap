import psycopg


def preflight(conn: psycopg.Connection, schema: str, table: str, column: str) -> str:
    """Check the table shape without changing it and return the primary key name."""
    row = conn.execute(
        """
        SELECT t.relkind = 'r' AND NOT t.relispartition,
               target.atttypid = 'pg_catalog.int4'::regtype,
               cardinality(pk.conkey), key_col.attname,
               key_col.atttypid = 'pg_catalog.int4'::regtype
        FROM pg_catalog.pg_class AS t
        JOIN pg_catalog.pg_namespace AS n ON n.oid = t.relnamespace
        LEFT JOIN pg_catalog.pg_attribute AS target
          ON target.attrelid = t.oid AND target.attname::text = %s
         AND target.attnum > 0 AND NOT target.attisdropped
        LEFT JOIN pg_catalog.pg_constraint AS pk
          ON pk.conrelid = t.oid AND pk.contype = 'p'
        LEFT JOIN pg_catalog.pg_attribute AS key_col
          ON key_col.attrelid = t.oid AND key_col.attnum = pk.conkey[1]
        WHERE n.nspname::text = %s AND t.relname::text = %s
        """,
        (column, schema, table),
    ).fetchone()

    name = f"{schema}.{table}"
    if row is None:
        raise ValueError(f"table {name} does not exist")

    ordinary, target_is_integer, key_size, key_name, key_is_integer = row
    if not ordinary:
        raise ValueError(f"{name} must be an ordinary table")
    if target_is_integer is None:
        raise ValueError(f"column {name}.{column} does not exist")
    if not target_is_integer:
        raise ValueError(f"column {name}.{column} must be integer")
    if key_size is None:
        raise ValueError(f"{name} has no primary key")
    if key_size != 1:
        raise ValueError(f"{name} needs a single-column primary key")
    if not key_is_integer:
        raise ValueError(f"primary key {name}.{key_name} must be integer")
    return key_name
