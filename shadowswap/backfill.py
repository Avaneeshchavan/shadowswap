"""Copy a finite range of live rows while the installed triggers keep mirroring."""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from time import monotonic, sleep

from psycopg import sql

from shadowswap.state import Run, load_run, save_progress, verify_tables
from shadowswap.triggers import guarded_change, mirror_columns, verify_mirror


TARGET_MS = 20
MAX_PAUSE_MS = 100


@dataclass(frozen=True)
class Batch:
    last_key: int | None
    through_key: int | None
    scanned: int
    inserted: int
    retries: int
    pause_ms: float = 0


def throttle_pause_ms(elapsed_ms, retries):
    """Give other sessions a turn after a slow or contended batch."""
    if retries:
        return MAX_PAUSE_MS
    return min(MAX_PAUSE_MS, max(0, elapsed_ms - TARGET_MS))


def copy_batch(conn, run: Run, batch_size: int, *, through_key: int | None = None) -> Batch:
    """Scan in key order. Only return after both the inserts and checkpoint commit."""
    if run.phase != "mirroring":
        raise ValueError("Backfill requires an active mirroring run")
    if batch_size <= 0:
        raise ValueError("Batch size must be positive")
    source = sql.Identifier(run.schema, run.table)
    shadow = sql.Identifier(run.schema, run.shadow)
    key = sql.Identifier(run.key)
    attempts = 0

    def attempt():
        nonlocal attempts
        attempts += 1
        if load_run(conn, run.schema, run.table, run.run_id) != run:
            raise ValueError("Migration state changed before backfill")
        conn.execute(sql.SQL("LOCK TABLE ONLY {} IN ROW EXCLUSIVE MODE").format(shadow))
        verify_tables(conn, run)
        verify_mirror(conn, run)
        columns = mirror_columns(conn, source, shadow, run.column, run.key, require_empty=False)
        rows = sql.SQL(", ").join(map(sql.Identifier, columns))
        # New inserts are already mirrored. Don't chase an ever-growing live table.
        upper = through_key
        if upper is None:
            (upper,) = conn.execute(sql.SQL("SELECT max({}) FROM {}").format(key, source)).fetchone()
        after = sql.SQL("")
        params = [upper]
        if run.last_key is not None:
            after = sql.SQL("AND {} > %s").format(key)
            params.append(run.last_key)
        params.append(batch_size)
        # FOR SHARE holds off deletes and updates through commit while letting
        # the app take shared row locks. A delete leaves no conflicting key.
        last, scanned, inserted = conn.execute(sql.SQL("""
            WITH batch AS MATERIALIZED (
                SELECT {rows} FROM {source} WHERE {key} <= %s {after}
                ORDER BY {key} LIMIT %s FOR SHARE
            ), copied AS (
                INSERT INTO {shadow} ({rows}) OVERRIDING SYSTEM VALUE
                SELECT {rows} FROM batch
                ON CONFLICT ({key}) DO NOTHING
                RETURNING 1
            )
            SELECT max({key}), count(*), (SELECT count(*) FROM copied) FROM batch
        """).format(rows=rows, source=source, shadow=shadow, key=key, after=after), params).fetchone()
        if scanned:
            save_progress(conn, run, last)
        return Batch(last if scanned else run.last_key, upper, scanned, inserted, attempts - 1)

    return guarded_change(conn, source, sql.SQL("ROW SHARE"), attempt, retry_deadlocks=True)


def backfill(conn, run: Run, batch_size: int = 5000, *, throttle=False) -> Iterator[Batch]:
    """Yield each committed batch. Resume from the saved key on a fresh invocation."""
    upper = None
    while True:
        start = monotonic()
        batch = copy_batch(conn, run, batch_size, through_key=upper)
        elapsed_ms = (monotonic() - start) * 1000
        if not batch.scanned:
            return
        upper = batch.through_key
        done = batch.scanned < batch_size or batch.last_key == upper
        if throttle and not done:
            batch = replace(batch, pause_ms=throttle_pause_ms(elapsed_ms, batch.retries))
        yield batch
        if done:
            return
        if batch.pause_ms:
            sleep(batch.pause_ms / 1000)
        run = replace(run, last_key=batch.last_key)
