"""Compare a guarded live table and its mirror without pausing app writes."""

import argparse
from dataclasses import dataclass
from uuid import UUID

import psycopg
from psycopg import sql

from shadowswap.guard import MigrationInProgress, migration_guard
from shadowswap.preflight import preflight
from shadowswap.state import Run, load_run, verify_tables
from shadowswap.triggers import guarded_change, mirror_columns, verify_mirror


@dataclass(frozen=True)
class Verification:
    live_rows: int
    shadow_rows: int
    missing: int
    extra: int
    different: int
    first_bad_key: int | None


class VerificationError(ValueError):
    def __init__(self, report: Verification):
        self.report = report
        super().__init__(
            f"Verification failed. Live rows={report.live_rows}, shadow rows={report.shadow_rows}, "
            f"missing={report.missing}, extra={report.extra}, different={report.different}, "
            f"first mismatched key={report.first_bad_key}"
        )


def verify(conn, run: Run) -> Verification:
    """Fail on any mismatch. The result describes one snapshot, never a permanent phase."""
    if run.phase != "mirroring":
        raise ValueError("Verification requires active mirroring")
    source = sql.Identifier(run.schema, run.table)
    shadow = sql.Identifier(run.schema, run.shadow)

    def compare():
        conn.execute(sql.SQL("LOCK TABLE ONLY {} IN ACCESS SHARE MODE").format(shadow))
        if load_run(conn, run.schema, run.table, run.run_id) != run:
            raise ValueError("Migration state changed before verification")
        verify_tables(conn, run)
        verify_mirror(conn, run)
        key = preflight(conn, run.schema, run.table, run.column,
                        mirror_trigger_oids=[oid for oid, _ in run.objects])
        if key != run.key:
            raise ValueError("Primary key changed before verification")
        mirror_columns(conn, source, shadow, run.column, key, require_empty=False)

        # One statement gives both scans the same snapshot. A NULL key can
        # only come from the unmatched side of the join. Compare generated
        # columns too, even though the copier omits them from its INSERT.
        row = conn.execute(sql.SQL("""
            SELECT count(l.{key}), count(s.{key}),
                   count(*) FILTER (WHERE s.{key} IS NULL),
                   count(*) FILTER (WHERE l.{key} IS NULL),
                   count(*) FILTER (WHERE l.{key} IS NOT NULL AND s.{key} IS NOT NULL
                                      AND ROW(l.*) IS DISTINCT FROM ROW(s.*)),
                   min(coalesce(l.{key}, s.{key}))
                       FILTER (WHERE ROW(l.*) IS DISTINCT FROM ROW(s.*))
            FROM ONLY {source} AS l FULL JOIN ONLY {shadow} AS s ON l.{key} = s.{key}
        """).format(source=source, shadow=shadow, key=sql.Identifier(key))).fetchone()
        report = Verification(*row)
        if report.missing or report.extra or report.different:
            raise VerificationError(report)
        verify_mirror(conn, run)
        return report

    return guarded_change(conn, source, sql.SQL("ACCESS SHARE"), compare)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("schema")
    parser.add_argument("table")
    parser.add_argument("run_id", type=UUID)
    args = parser.parse_args()
    try:
        with migration_guard(args.schema, args.table) as owner:
            run = load_run(owner, args.schema, args.table, args.run_id)
            report = verify(owner, run)
    except (MigrationInProgress, ValueError, psycopg.Error) as error:
        raise SystemExit(str(error)) from None
    print(f"Verified {report.live_rows:,} rows in {run.schema}.{run.table}. Mirroring remains active.")


if __name__ == "__main__":
    main()
