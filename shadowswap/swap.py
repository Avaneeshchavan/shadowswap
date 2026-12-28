"""Experimental cutover for disposable swap tests only."""

from psycopg import sql

from shadowswap.guard import LOCK_NAMESPACE, MigrationInProgress
from shadowswap.preflight import preflight
from shadowswap.state import Run, change_phase, load_run, verify_tables
from shadowswap.triggers import drop_mirror, guarded_change, mirror_columns, verify_mirror
from shadowswap.verify import verify


def _check_cutover(conn, run, source, shadow):
    """Both tables are locked. Recheck the catalog before changing either one."""
    if load_run(conn, run.schema, run.table, run.run_id) != run:
        raise ValueError("Migration state changed before swap")
    verify_tables(conn, run)
    verify_mirror(conn, run)
    live_key = preflight(conn, run.schema, run.table, run.column,
                         mirror_trigger_oids=[oid for oid, _ in run.objects])
    shadow_key = preflight(conn, run.schema, run.shadow, run.column, widened=True)
    if live_key != run.key or shadow_key != run.key:
        raise ValueError("Primary key changed before swap")
    mirror_columns(conn, source, shadow, run.column, run.key, require_empty=False)
    (same_owner,) = conn.execute("""
        SELECT live.relowner = shadow.relowner
        FROM pg_class live, pg_class shadow
        WHERE live.oid = %s AND shadow.oid = %s
    """, (run.source_oid, run.shadow_oid)).fetchone()
    if not same_owner:
        raise ValueError("Source and shadow have different owners. Refusing to change table owner.")


def _handoff_id(conn, run, source, shadow):
    key = sql.Identifier(run.key)
    identity, default, original, replacement = conn.execute("""
        SELECT a.attidentity, pg_get_expr(d.adbin, d.adrelid),
               pg_get_serial_sequence(%s, a.attname), pg_get_serial_sequence(%s, a.attname)
        FROM pg_attribute a LEFT JOIN pg_attrdef d
          ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = %s AND a.attname = %s AND NOT a.attisdropped
    """, (source.as_string(conn), shadow.as_string(conn), run.source_oid, run.key)).fetchone()
    if original is None:
        if default or identity or replacement:
            raise ValueError("Expected a plain key or an owned ID sequence")
        return

    def sequence(name):
        schema, relation, increment, cycle, minimum, maximum = conn.execute("""
            SELECT n.nspname, c.relname, s.seqincrement, s.seqcycle, s.seqmin, s.seqmax
            FROM pg_sequence s JOIN pg_class c ON c.oid = s.seqrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE s.seqrelid = %s::regclass
        """, (name,)).fetchone()
        if (increment, cycle, minimum) != (1, False, 1) or maximum not in (2**31 - 1, 2**63 - 1):
            raise ValueError("Expected an increment-one ID sequence with default bounds and no cycle")
        return sql.Identifier(schema, relation)

    old = sequence(original)
    if identity:
        if not replacement:
            raise ValueError("Missing shadow identity sequence")
        target = sequence(replacement)
    else:
        expected = conn.execute(
            "SELECT format('nextval(%%L::regclass)', %s::regclass::text)", (original,)
        ).fetchone()[0]
        if replacement or default != expected:
            raise ValueError("Expected a simple serial default")
        target = old

    # Fence allocation before reading the high-water mark, including cached IDs.
    conn.execute(sql.SQL("ALTER SEQUENCE {} NO CYCLE").format(old))
    last, called = conn.execute(sql.SQL("SELECT last_value, is_called FROM {}").format(old)).fetchone()
    (highest,) = conn.execute(sql.SQL("SELECT max({}) FROM {}").format(key, source)).fetchone()
    restart = max(last + int(called), highest + 1 if highest is not None else 1)
    if run.column == run.key:
        conn.execute(sql.SQL("ALTER SEQUENCE {} AS bigint NO MAXVALUE").format(target))
    conn.execute(sql.SQL("ALTER SEQUENCE {} RESTART WITH {}").format(target, restart))
    if not identity:
        conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} DROP DEFAULT").format(source, key))
        conn.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY {}.{}").format(old, shadow, key))
        conn.execute(sql.SQL("""
            ALTER TABLE {} ALTER COLUMN {} SET DEFAULT nextval({}::regclass)
        """).format(shadow, key, sql.Literal(original)))


def _names(conn, oid):
    # A constraint rename also renames its backing index. Match standalone
    # indexes separately, ignoring only the index and table names.
    rows = conn.execute("""
        SELECT 'constraint', conname, pg_get_constraintdef(oid)
        FROM pg_constraint WHERE conrelid = %s
        UNION ALL
        SELECT 'index', c.relname, pg_get_indexdef(i.indexrelid)
        FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
        WHERE i.indrelid = %s AND NOT EXISTS (
            SELECT 1 FROM pg_constraint WHERE conindid = i.indexrelid AND conrelid = i.indrelid
        )
    """, (oid, oid))
    names = {}
    for kind, name, definition in rows:
        if kind == "index":
            if definition.count(" USING ") != 1:
                raise ValueError(f"Cannot match index {name}")
            prefix, body = definition.split(" USING ")
            definition = (prefix.startswith("CREATE UNIQUE INDEX "), body)
        if (kind, definition) in names:
            raise ValueError(f"Ambiguous {kind} definition for {name}")
        names[kind, definition] = name
    return names


def _restore_names(conn, run, source, shadow):
    original = _names(conn, run.source_oid)
    copied = _names(conn, run.shadow_oid)
    if original.keys() != copied.keys():
        raise ValueError("Index or constraint definitions differ")
    for number, (signature, name) in enumerate(original.items()):
        current = copied[signature]
        if current == name:
            continue
        retired = sql.Identifier(f"shadowswap_old_{run.source_oid}_{number}")
        if signature[0] == "constraint":
            rename = sql.SQL("ALTER TABLE {} RENAME CONSTRAINT {} TO {}")
            conn.execute(rename.format(source, sql.Identifier(name), retired))
            conn.execute(rename.format(shadow, sql.Identifier(current), sql.Identifier(name)))
        else:
            rename = sql.SQL("ALTER INDEX {} RENAME TO {}")
            conn.execute(rename.format(sql.Identifier(run.schema, name), retired))
            conn.execute(rename.format(sql.Identifier(run.schema, current), sql.Identifier(name)))


def _retire(conn, run, source):
    drop_mirror(conn, source, sql.Identifier(run.schema, f"shadowswap_mirror_{run.source_oid}"))
    reject = sql.Identifier(run.schema, f"shadowswap_retired_{run.source_oid}")
    conn.execute(sql.SQL("""
        CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'ShadowSwap blocks writes to a retired table';
        END
        $$
    """).format(reject))
    conn.execute(sql.SQL("""
        CREATE TRIGGER shadowswap_retired BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE
        ON {} FOR EACH STATEMENT EXECUTE FUNCTION {}()
    """).format(source, reject))


def _rename_table(conn, table, name):
    conn.execute(sql.SQL("ALTER TABLE {} RENAME TO {}").format(table, sql.Identifier(name)))


class SnapshotConflict(ValueError):
    """A client might not see every backfilled row."""


def _check_snapshots(conn, fence):
    # xmin is a conservative lower bound, not the time a snapshot was taken.
    # Compare XID ages so a wraparound doesn't invert the ordering.
    if not conn.execute("SELECT pg_has_role('pg_read_all_stats', 'USAGE')").fetchone()[0]:
        raise ValueError("Checking old snapshots requires pg_read_all_stats visibility")
    conn.execute("SELECT pg_stat_clear_snapshot()")
    rows = conn.execute("""
        SELECT pid FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
          AND backend_type = 'client backend'
          AND (state = 'disabled' OR age(backend_xmin) >= age(%s::xid))
        ORDER BY pid
    """, (fence,)).fetchall()
    if rows:
        pids = ", ".join(str(pid) for pid, in rows)
        raise SnapshotConflict(f"Possible pre-copy snapshot in PID(s) {pids}. Retry after it ends.")


def swap(conn, run: Run):
    """Analyze and verify while mirroring, then commit the handoff as one change."""
    if run.schema != "swap_test":
        raise ValueError("Swap is limited to disposable tables in swap_test")
    if run.phase != "mirroring":
        raise ValueError("Swap requires active mirroring")
    source = sql.Identifier(run.schema, run.table)
    shadow = sql.Identifier(run.schema, run.shadow)

    def analyze():
        conn.execute(sql.SQL("LOCK TABLE ONLY {} IN SHARE UPDATE EXCLUSIVE MODE").format(shadow))
        verify_tables(conn, run)
        conn.execute(sql.SQL("ANALYZE {}").format(shadow))
        # This transaction commits after copying and before verification.
        return conn.execute("SELECT pg_current_xact_id()::xid").fetchone()[0]

    def cutover():
        conn.execute(sql.SQL("LOCK TABLE ONLY {} IN ACCESS EXCLUSIVE MODE").format(shadow))
        _check_snapshots(conn, fence)
        _check_cutover(conn, run, source, shadow)
        (guarded,) = conn.execute(
            "SELECT pg_try_advisory_xact_lock(%s, %s::oid::integer)",
            (LOCK_NAMESPACE, run.shadow_oid),
        ).fetchone()
        if not guarded:
            raise MigrationInProgress("Another session guards the shadow")
        _handoff_id(conn, run, source, shadow)
        _restore_names(conn, run, source, shadow)
        _retire(conn, run, source)
        _rename_table(conn, source, run.table + "__old")
        _rename_table(conn, shadow, run.table)
        change_phase(conn, run, "swapped")

    fence = guarded_change(conn, source, sql.SQL("ACCESS SHARE"), analyze)
    verify(conn, run)
    guarded_change(conn, source, sql.SQL("ACCESS EXCLUSIVE"), cutover)
