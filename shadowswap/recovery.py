"""Resume or abort a pre-swap run on a newly guarded session."""

import argparse
from uuid import UUID

import psycopg
from psycopg import sql

from shadowswap.db import connect_demo
from shadowswap.guard import MigrationInProgress, migration_guard
from shadowswap.preflight import preflight
from shadowswap.state import Run, change_phase, load_run, verify_tables
from shadowswap.triggers import (
    drop_mirror, guarded_change, install_triggers, mirror_columns, verify_mirror,
)


def _recover(conn, run, *, aborting):
    source = sql.Identifier(run.schema, run.table)
    shadow = sql.Identifier(run.schema, run.shadow)
    mode = sql.SQL("ACCESS EXCLUSIVE" if aborting else "SHARE UPDATE EXCLUSIVE")

    def recover():
        current = load_run(conn, run.schema, run.table, run.run_id)
        if current != run:
            raise ValueError("Migration state changed during recovery")
        conn.execute(sql.SQL("LOCK TABLE ONLY {} IN {} MODE").format(shadow, mode))
        verify_tables(conn, run)
        verify_mirror(conn, run)
        if aborting:
            if run.phase == "mirroring":
                function = sql.Identifier(run.schema, f"shadowswap_mirror_{run.source_oid}")
                drop_mirror(conn, source, function)
            conn.execute(sql.SQL("DROP TABLE {} RESTRICT").format(shadow))
            change_phase(conn, run, "aborted")
        else:
            key = preflight(conn, run.schema, run.table, run.column,
                            mirror_trigger_oids=[oid for oid, _ in run.objects])
            if key != run.key:
                raise ValueError("Primary key changed since installation")
            mirror_columns(conn, source, shadow, run.column, key, require_empty=False)

    guarded_change(conn, source, mode, recover)


def resume(conn, run: Run) -> Run:
    """Complete a missing installation or validate the existing mirror in place."""
    if run.phase == "shadow_ready":
        if load_run(conn, run.schema, run.table) != run:
            raise ValueError("Migration state changed before installation")
        install_triggers(conn, run.schema, run.table, run.column)
    elif run.phase == "mirroring":
        _recover(conn, run, aborting=False)
    else:
        raise ValueError(f"Cannot resume a run in phase {run.phase}")
    return load_run(conn, run.schema, run.table, run.run_id)


def abort(conn, run: Run) -> Run:
    """Remove only this pre-swap run's objects and record the abort atomically."""
    if run.phase == "aborted":
        return run
    if run.phase not in ("shadow_ready", "mirroring", "detached"):
        raise ValueError(f"Cannot abort a run in phase {run.phase}")
    _recover(conn, run, aborting=True)
    return load_run(conn, run.schema, run.table, run.run_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "resume", "abort"))
    parser.add_argument("schema")
    parser.add_argument("table")
    parser.add_argument("run_id", type=UUID, nargs="?")
    args = parser.parse_args()
    if args.action != "status" and not args.run_id:
        parser.error("use status to find the run ID before resuming or aborting")
    try:
        if args.action == "status":
            with connect_demo() as conn:
                run = load_run(conn, args.schema, args.table, args.run_id)
        else:
            with migration_guard(args.schema, args.table) as conn:
                run = load_run(conn, args.schema, args.table, args.run_id)
                run = resume(conn, run) if args.action == "resume" else abort(conn, run)
    except (MigrationInProgress, ValueError, psycopg.Error) as error:
        raise SystemExit(str(error)) from None
    print(f"{run.schema}.{run.table}  {run.run_id}  {run.phase}  last_key={run.last_key}")


if __name__ == "__main__":
    main()
