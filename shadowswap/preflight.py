import psycopg


def preflight(conn: psycopg.Connection, schema: str, table: str, column: str, *,
              mirror_trigger_oids=(), widened=False) -> str:
    """Check table shape and dependencies without writes and return the key name."""
    target_type = "pg_catalog.int8" if widened else "pg_catalog.int4"
    row = conn.execute(
        """
        SELECT CASE
                 WHEN t.relkind = 'p' THEN 'is a partitioned table'
                 WHEN t.relispartition THEN 'is a partition'
                 WHEN t.relkind <> 'r' THEN 'must be an ordinary table'
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_inherits WHERE inhparent = t.oid
                 ) THEN 'has inheritance children'
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_inherits WHERE inhrelid = t.oid
                 ) THEN 'inherits from another table'
               END AS table_problem,
               target.atttypid = %s::regtype,
               cardinality(pk.conkey), key_col.attname,
               key_col.attnum = target.attnum OR key_col.atttypid = 'pg_catalog.int4'::regtype,
               CASE
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_attribute AS a
                     WHERE a.attrelid = t.oid AND a.attidentity <> ''
                       AND a.attnum <> key_col.attnum AND NOT a.attisdropped
                 ) THEN 'has an unsupported identity outside the primary key'
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_constraint AS fk
                     WHERE fk.contype = 'f' AND fk.confrelid = t.oid
                 ) THEN 'is referenced by a foreign key'
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_constraint AS fk
                     WHERE fk.contype = 'f' AND fk.conrelid = t.oid
                 ) THEN 'has an outgoing foreign key'
                 -- PostgreSQL records a view's dependencies on its rewrite rule.
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_depend AS d
                     JOIN pg_catalog.pg_rewrite AS r ON r.oid = d.objid
                     JOIN pg_catalog.pg_class AS v ON v.oid = r.ev_class
                     WHERE d.refclassid = 'pg_catalog.pg_class'::regclass
                       AND d.refobjid = t.oid
                       AND d.classid = 'pg_catalog.pg_rewrite'::regclass
                       AND v.relkind IN ('v', 'm')
                 ) THEN 'has a dependent view or materialized view'
                 -- The view includes schema-wide and all-table publications.
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_publication_tables AS pub
                     WHERE pub.schemaname = n.nspname AND pub.tablename = t.relname
                 ) THEN 'belongs to a logical replication publication'
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_trigger AS tr
                     WHERE tr.tgrelid = t.oid AND NOT tr.tgisinternal
                       AND NOT (tr.oid = ANY(%s::oid[])
                                AND tr.tgname IN ('shadowswap_rows', 'shadowswap_truncate'))
                 ) THEN 'has a user-defined trigger'
                 WHEN t.relacl <> acldefault('r', t.relowner)
                   THEN 'has nondefault table privileges'
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_attribute AS a
                     WHERE a.attrelid = t.oid AND NOT a.attisdropped
                       AND a.attacl <> acldefault('c', t.relowner)
                 ) THEN 'has nondefault column privileges'
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_depend AS d
                     JOIN pg_catalog.pg_class AS seq ON seq.oid = d.objid
                     WHERE d.refclassid = 'pg_catalog.pg_class'::regclass
                       AND d.refobjid = t.oid
                       AND d.classid = 'pg_catalog.pg_class'::regclass
                       AND d.deptype IN ('a', 'i') AND seq.relkind = 'S'
                       AND seq.relacl <> acldefault('s', seq.relowner)
                 ) THEN 'owns a sequence with nondefault privileges'
                 WHEN t.relrowsecurity OR t.relforcerowsecurity
                   THEN 'has row-level security settings'
                 WHEN EXISTS (
                     SELECT 1 FROM pg_catalog.pg_policy AS p WHERE p.polrelid = t.oid
                 ) THEN 'has a row-level security policy'
               END AS blocker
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
        (target_type, list(mirror_trigger_oids), column, schema, table),
    ).fetchone()

    name = f"{schema}.{table}"
    if row is None:
        raise ValueError(f"table {name} does not exist")

    table_problem, target_matches, key_size, key_name, key_matches, blocker = row
    if table_problem:
        raise ValueError(f"{name} {table_problem}")
    if target_matches is None:
        raise ValueError(f"column {name}.{column} does not exist")
    if not target_matches:
        expected = "bigint" if widened else "integer"
        raise ValueError(f"column {name}.{column} must be {expected}")
    if key_size is None:
        raise ValueError(f"{name} has no primary key")
    if key_size != 1:
        raise ValueError(f"{name} needs a single-column primary key")
    if not key_matches:
        raise ValueError(f"primary key {name}.{key_name} must be integer")
    if blocker:
        raise ValueError(f"{name} {blocker}")
    return key_name
