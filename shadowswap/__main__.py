"""Widen one integer column to bigint in the local PostgreSQL database."""

import argparse
import os
from uuid import UUID

import psycopg

from shadowswap.backfill import backfill
from shadowswap.db import connect_target
from shadowswap.guard import MigrationInProgress, migration_guard
from shadowswap.recovery import abort, resume
from shadowswap.shadow import create_shadow
from shadowswap.state import load_run, run_history
from shadowswap.swap import swap


def parse_args():
    parser = argparse.ArgumentParser(prog="shadowswap", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)

    def command(name, help_text):
        sub = commands.add_parser(name, help=help_text, description=help_text)
        sub.add_argument("schema")
        sub.add_argument("table")
        return sub

    start = command("run", "Start a new migration and swap the tables.")
    start.add_argument("column", help="integer column to widen to bigint")
    status = command("status", "Show the active and finished runs, or one run by ID.")
    status.add_argument("run_id", type=UUID, nargs="?")
    restart = command("resume", "Continue a saved migration or confirm a committed swap.")
    restart.add_argument("run_id", type=UUID)
    cancel = command("abort", "Remove a stopped migration's objects before cutover.")
    cancel.add_argument("run_id", type=UUID)
    for sub in (start, restart):
        sub.add_argument("--batch-size", type=int, default=5000, help="rows per batch (default 5000)")
        sub.add_argument("--throttle", action="store_true",
                         help="pause between batches after slow copies or lock retries")
    args = parser.parse_args()
    if args.action in ("run", "resume") and args.batch_size <= 0:
        parser.error("--batch-size must be positive")
    return args


def show(run):
    print(f"{run.schema}.{run.table}  run_id={run.run_id}  column={run.column}  "
          f"phase={run.phase}  last_key={run.last_key}", flush=True)


def migrate(args):
    with migration_guard(args.schema, args.table, connect=connect_target) as owner:
        if args.action == "run":
            create_shadow(owner, args.schema, args.table, args.column,
                          demo_volume="SHADOWSWAP_DSN" not in os.environ)
            run = load_run(owner, args.schema, args.table)
            show(run)
        else:
            run = load_run(owner, args.schema, args.table, args.run_id)
        if args.action == "abort":
            return abort(owner, run)
        run = resume(owner, run)
        if run.phase == "swapped":
            return run

        for batch in backfill(owner, run, args.batch_size, throttle=args.throttle):
            print(f"Copied batch through last_key={batch.last_key}  "
                  f"inserted={batch.inserted}  retries={batch.retries}  "
                  f"pause_ms={batch.pause_ms:.1f}", flush=True)
        # Each batch commits its own checkpoint. Swap requires the current record.
        run = load_run(owner, args.schema, args.table, run.run_id)
        print("Analyzing, verifying and swapping", flush=True)
        swap(owner, run)
        return load_run(owner, args.schema, args.table, run.run_id)


def main():
    args = parse_args()
    try:
        if args.action == "status":
            with connect_target() as conn:
                if args.run_id:
                    show(load_run(conn, args.schema, args.table, args.run_id))
                else:
                    runs = run_history(conn, args.schema, args.table)
                    if not runs:
                        raise ValueError(f"No matching migration for {args.schema}.{args.table}")
                    for run in runs:
                        show(run)
        else:
            show(migrate(args))
    except (MigrationInProgress, ValueError, psycopg.Error) as error:
        raise SystemExit(str(error)) from None
    except KeyboardInterrupt:
        raise SystemExit("Interrupted. Check status before resuming or aborting.") from None


if __name__ == "__main__":
    main()
