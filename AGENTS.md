# ShadowSwap working agreement

Build ShadowSwap, a local PostgreSQL schema changer, one small lesson at a time.
Read PROGRESS.md first to find the current lesson and any unanswered quiz.

## Teaching loop

1. Use Karpathy Guidelines. Inspect only relevant files. State the goal, why
   it matters, one rejected alternative, assumptions and how to check success.
2. Write one failing test, implement the smallest working change, then run it.
   Report failures and measured results honestly. Never invent benchmarks.
3. Walk through a real example in simple words, naming files and functions.
4. Ask exactly three questions, including “why not X?” and “what breaks if…?”.
   Stop. Correct answers and wait for the student to explain the ideas in
   their own words before starting the next lesson.

Keep explanations short. Avoid dumping files. Announce useful skills and
plugins when used. Delegate only useful independent checks. Keep changes
scoped. Ask before installing anything or adding a dependency. Use free local
tools, Python 3.12+, psycopg 3, PostgreSQL 16+ in Docker, pytest and FastAPI.
Commit each passed lesson with its tests and notes. Keep unpassed lessons
uncommitted. Keep passwords out of connection errors and tracebacks.
Never commit passwords or generated logs. The initial public
GitHub publication is approved. Ask before other external publication.

## Safety rules for the migration

- Run swaps only on disposable tables until all four swap lessons pass.
  Quiz separately on the transaction and ID handoff, final safety checks
  and ownership, waiting writes and crashes, then lock waits. Show results
  with autovacuum and a long app transaction before choosing a timeout.
- Preserve every confirmed write. Allow only one run per table. Refuse
  unsupported schemas with an explanation. Test every case below.
- Use short lock_timeout settings and safe retries for every migration step
  locking the live table. Keep backfill lock_timeout below deadlock_timeout.
  Force a conflict with a multi-row app transaction and test batch rollback
  and retry. Retry the entire backfill batch after a lock timeout (55P03)
  or a detected deadlock (40P01). Never cancel the app to force a swap.
- Create a shadow table, mirror writes with triggers, then copy in small
  primary-key batches. Lock source rows during each batch. Ignore conflicts
  only on the primary key. Test concurrent deletes and newer values. Save
  progress in the batch transaction. Guard key changes and TRUNCATE.
- Throttle from database or batch signals. Use app request latency only
  for measurement. Pause between committed batches with row locks released.
- Compare all rows at a consistent snapshot. Keep triggers active until the
  short atomic swap. Test waiting writes, long blockers, kill and resume at
  each stage, and safe abort before swap. Never undo a committed swap by
  blindly switching back.
- Before the swap, ANALYZE the populated shadow. Preserve original index
  and constraint names at cutover. Test planner statistics and a named
  ON CONFLICT ON CONSTRAINT upsert.
- Support serial and identity keys through swap. After a regular column,
  make widening an integer ID to bigint the main demo. Test sequence
  ownership, next values and crossing the old integer limit.
- Refuse foreign keys in either direction, dependent views, existing triggers,
  unsupported grants and row-level security. Repeat safety checks under
  both swap locks. Preserve the owner or refuse. Estimate disk needs. Stop on
  known shortage and ask for confirmation when free space is unknown.
- Leave automatic prepared statements on in the load generator. Record
  errors and confirmed writes separately, including recovered errors.
  Retry the specific cached result type failure once for standalone
  requests after rollback. Never retry an unknown commit automatically.
  Test client behavior after swap. Refuse possible old snapshots under
  both locks. Keep swap waits at most 150 ms and half deadlock_timeout.

## Roadmap and handoff

1. Establish a local connection, seed a configurable number of rows, generate
   traffic, record confirmed writes, graph latency and measure plain ALTER
   TABLE. Aim for ten million rows for the baseline and demo if feasible.
2. Implement safety checks, shadow creation, triggers and resumable backfill.
3. Verify, swap, abort, throttle and run crash tests.
4. Benchmark ten million rows if feasible, package the CLI, add a one-command
   demo with a kill option, GitHub Actions and a README with diagram and limits.

Update this agreement when rules change. Keep PROGRESS.md current with what
passed, what is next and open bugs. Record decisions, fixes, measurements and
interview questions in docs/INTERVIEW.md. End with a mock interview, then
write resume bullets using measured results.
