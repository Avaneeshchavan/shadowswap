"""Mirror writes in the application's transaction while a migration is active."""

from dataclasses import dataclass

from psycopg import pq, sql

from shadowswap.baseline import retry_lock
from shadowswap.guard import require_guard
from shadowswap.preflight import preflight
from shadowswap.state import change_phase, load_run, verify_tables


@dataclass(frozen=True)
class InstalledTriggers:
    schema: str
    table: str
    source_oid: int
    objects: tuple[tuple[int, str], ...]


def _objects(conn, source, function):
    # CREATE OR REPLACE can change a definition without changing its OID.
    return tuple(conn.execute("""
        SELECT oid, tgenabled::text || ' ' || pg_get_triggerdef(oid) FROM pg_trigger
        WHERE tgrelid = %s::regclass AND tgname IN ('shadowswap_rows', 'shadowswap_truncate')
        UNION ALL
        SELECT oid, pg_get_functiondef(oid) FROM pg_proc WHERE oid = to_regprocedure(%s)
        ORDER BY 1, 2
    """, (source.as_string(conn), function.as_string(conn) + "()")))


def guarded_change(conn, source, mode, change, *, retry_deadlocks=False):
    if not conn.autocommit or conn.info.transaction_status != pq.TransactionStatus.IDLE:
        raise ValueError("Start a guarded change outside any existing transaction")

    def attempt():
        with conn.transaction():
            conn.execute("SET LOCAL search_path = pg_catalog")
            # Stop waiting before PostgreSQL can interrupt ordinary autovacuum.
            (ms,) = conn.execute("""
                SELECT setting::integer FROM pg_settings WHERE name = 'deadlock_timeout'
            """).fetchone()
            if ms < 2:
                raise ValueError("deadlock_timeout is too short for guarded changes")
            timeout = f"{min(150, ms // 2)}ms"
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (timeout,))
            conn.execute(sql.SQL("LOCK TABLE ONLY {} IN {} MODE").format(source, mode))
            require_guard(conn, source.as_string(conn))
            return change()

    return retry_lock(attempt, retry_deadlocks=retry_deadlocks)


def mirror_columns(conn, source, shadow, column, key, *, require_empty):
    def shape(relation):
        return conn.execute("""
            SELECT attname, atttypid::regtype::text, atttypmod, attgenerated, attnotnull
            FROM pg_attribute
            WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped
            ORDER BY attnum
        """, (relation.as_string(conn),)).fetchall()

    expected = [
        (name, "bigint" if name == column else kind, mod, generated, required)
        for name, kind, mod, generated, required in shape(source)
    ]
    if shape(shadow) != expected:
        raise ValueError("Unexpected shadow columns. Refusing to mirror writes.")
    # ON CONFLICT needs a non-deferrable primary key on the same column.
    valid = conn.execute("""
        SELECT 1 FROM pg_constraint pk
        JOIN pg_attribute a ON a.attrelid = pk.conrelid AND pk.conkey = ARRAY[a.attnum]
        WHERE pk.conrelid = %s::regclass AND pk.contype = 'p' AND NOT pk.condeferrable
          AND a.attname = %s AND NOT EXISTS (
              SELECT 1 FROM pg_trigger WHERE tgrelid = pk.conrelid AND NOT tgisinternal
          )
    """, (shadow.as_string(conn), key)).fetchone()
    if not valid:
        raise ValueError("Expected a shadow with a matching primary key and no user triggers")
    if require_empty and conn.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(shadow)).fetchone():
        raise ValueError("Expected an empty shadow before installing triggers")
    return [name for name, _, _, generated, _ in expected if not generated]


def _mirror_body(shadow, key, columns):
    updates = [
        sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(col))
        for col in columns if col != key
    ]
    action = sql.SQL("NOTHING")
    if updates:
        action = sql.SQL("UPDATE SET {}").format(sql.SQL(", ").join(updates))
    return sql.SQL("""
        BEGIN
            IF TG_OP = 'TRUNCATE' THEN
                RAISE EXCEPTION 'ShadowSwap blocks TRUNCATE during migration';
            ELSIF TG_OP = 'DELETE' THEN
                DELETE FROM {shadow} AS dest WHERE dest.{key} = OLD.{key};
            ELSIF TG_OP = 'UPDATE' AND OLD.{key} IS DISTINCT FROM NEW.{key} THEN
                RAISE EXCEPTION 'ShadowSwap blocks primary key changes during migration';
            ELSE
                INSERT INTO {shadow} ({columns}) OVERRIDING SYSTEM VALUE
                VALUES ({values}) ON CONFLICT ({key}) DO {action};
            END IF;
            RETURN NULL;
        END
    """).format(
        shadow=shadow, key=sql.Identifier(key), action=action,
        columns=sql.SQL(", ").join(map(sql.Identifier, columns)),
        values=sql.SQL(", ").join(sql.SQL("NEW.{}").format(sql.Identifier(c)) for c in columns),
    )


def install_triggers(conn, schema, table, column) -> InstalledTriggers:
    """Install both triggers atomically. Keep the returned IDs for safe removal."""
    source = sql.Identifier(schema, table)
    shadow = sql.Identifier(schema, table + "__shadow")

    def install():
        key = preflight(conn, schema, table, column)
        conn.execute(sql.SQL("LOCK TABLE ONLY {} IN SHARE ROW EXCLUSIVE MODE").format(shadow))
        run = load_run(conn, schema, table)
        verify_tables(conn, run)
        if (run.phase, run.column, run.key) != ("shadow_ready", column, key):
            raise ValueError("Migration state does not match this trigger installation")
        oid = run.source_oid
        function = sql.Identifier(schema, f"shadowswap_mirror_{oid}")
        columns = mirror_columns(conn, source, shadow, column, key, require_empty=True)
        body = _mirror_body(shadow, key, columns)
        conn.execute(sql.SQL("""
            CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql
            SET search_path = pg_catalog AS {}
        """).format(function, sql.Literal(body.as_string(conn))))
        conn.execute(sql.SQL("""
            CREATE TRIGGER shadowswap_rows AFTER INSERT OR UPDATE OR DELETE ON {}
            FOR EACH ROW EXECUTE FUNCTION {}()
        """).format(source, function))
        conn.execute(sql.SQL("""
            CREATE TRIGGER shadowswap_truncate BEFORE TRUNCATE ON {}
            FOR EACH STATEMENT EXECUTE FUNCTION {}()
        """).format(source, function))
        objects = _objects(conn, source, function)
        change_phase(conn, run, "mirroring", objects)
        return InstalledTriggers(schema, table, oid, objects)

    return guarded_change(conn, source, sql.SQL("SHARE ROW EXCLUSIVE"), install)


def verify_mirror(conn, run):
    source = sql.Identifier(run.schema, run.table)
    function = sql.Identifier(run.schema, f"shadowswap_mirror_{run.source_oid}")
    if _objects(conn, source, function) != run.objects:
        raise ValueError("Installed triggers or function changed. Refusing recovery.")


def drop_mirror(conn, source, function):
    conn.execute(sql.SQL("DROP TRIGGER shadowswap_rows ON {}").format(source))
    conn.execute(sql.SQL("DROP TRIGGER shadowswap_truncate ON {}").format(source))
    conn.execute(sql.SQL("DROP FUNCTION {}() RESTRICT").format(function))


def remove_triggers(conn, installed: InstalledTriggers) -> None:
    """On pre-swap abort, remove this run's triggers and function, leaving both tables."""
    source = sql.Identifier(installed.schema, installed.table)
    function = sql.Identifier(installed.schema, f"shadowswap_mirror_{installed.source_oid}")

    def remove():
        (oid,) = conn.execute("SELECT %s::regclass::oid", (source.as_string(conn),)).fetchone()
        if oid != installed.source_oid:
            raise ValueError("Source table changed. Refusing removal.")
        current = _objects(conn, source, function)
        if not current:
            return
        if current != installed.objects:
            raise ValueError("Installed triggers or function changed. Refusing removal.")
        run = load_run(conn, installed.schema, installed.table)
        if run.phase != "mirroring" or run.objects != current:
            raise ValueError("Stored trigger identities changed. Refusing removal.")
        drop_mirror(conn, source, function)
        change_phase(conn, run, "detached")

    guarded_change(conn, source, sql.SQL("ACCESS EXCLUSIVE"), remove)
