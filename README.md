# ShadowSwap

ShadowSwap is a local experiment in widening a PostgreSQL integer column to
bigint while an application keeps reading and writing. The goal is to compare
a plain `ALTER TABLE` with a copy kept in sync by triggers, followed by a
short table swap.

**In progress.** The local CLI can mirror writes, backfill the shadow,
verify every row and swap the tables. Use disposable local tables.
The swap repeats dependency checks on both locked tables and
refuses different owners. It uses the smaller of 150 ms and half the
session's `deadlock_timeout` per lock acquisition, with up to ten attempts.

## Try the live demo

From the repository root on macOS or Linux, with Docker running, Compose
v2 and Python 3.12+ with venv installed, run

```sh
./demo
```

The first run installs psycopg, FastAPI and Uvicorn in `.venv-demo/`
and needs access to PyPI and the PostgreSQL 16 image. The demo creates
its own password, loopback port and disposable database. It seeds 50,000
orders and starts four workers. No prior seed or password file is needed.

The browser opens a live latency graph. If it stays closed, open the
printed URL. During copying, click **Kill copier**. Watch the checkpoint
hold steady while writes continue, then click **Resume migration**.
**Pause view** freezes only the display. You can also let the run finish
uninterrupted.

- `./demo --kill` automatically kills the copier halfway and resumes
  after four seconds.
- `./demo --kill --headless --rows 2000` skips opening the browser
  and exits after checking the results.

The graph shows the selected time window. The final verification covers
the full run, including receipts, contents, table identities and generated
IDs above the old integer limit. Logs stay in `runs/demo_<id>/`. The demo
removes its own database after the run. Press Ctrl+C to close the graph.
Pressing Ctrl+C during the run stops the whole demo and removes that
database. Use **Kill copier** to practice recovery within a running demo.

### Old snapshots

A transaction can take a snapshot before backfill without touching the
source. It can then miss copied rows after promotion. PostgreSQL documents
a similar [MVCC caveat for table rewrites](https://www.postgresql.org/docs/16/mvcc-caveats.html).
ShadowSwap checks other local client sessions in the same database under
both swap locks. It refuses a possible old snapshot and reports the PID.
Let the transaction finish and try again. Do not cancel the application.

This requires statistics visibility and assumes the local primary with
ordinary client connections. The [backend_xmin horizon](https://www.postgresql.org/docs/16/monitoring-stats.html)
can be older than the snapshot, so unrelated or newer clients may block
promotion too. The check cannot certify visibility on replicas or in
background workers. Even before promotion, an old transaction updating
through the mirror can get a serialization error. It must handle that
failure at the transaction boundary.

### Disposable lock experiment

Run `SHADOWSWAP_VACUUM_TEST=1 python3 -m pytest -q -s tests/test_swap_timeout.py`
on the local PostgreSQL 16 setup with a one-second deadlock timeout.
Allow two vacuum cycles. Only the comparison test uses a 1,500 ms swap
wait, which can interrupt ordinary autovacuum on its scratch table.

## v1 limits

Preflight requires an ordinary table and an `integer` target column.
The primary key must be a single `integer` column. Each checkpoint needs
one value that uniquely identifies a row.

### Unsupported dependencies and settings

- Inheritance parents or children, including partitioned tables and partitions
- Foreign keys in either direction
- Dependent views or materialized views
- Logical replication publications that include the table directly,
  through its schema or through `FOR ALL TABLES`
- User-defined triggers
- Identity columns outside the primary key
- Nondefault privileges on the table, its columns or its owned sequences
- Row-level security settings or policies

Swapping table names can leave dependencies attached to the old table.
Broad publications can also include the shadow copy itself.

## Run locally

Use Docker Compose, Python 3.12 or newer, psycopg 3, pytest and FastAPI with
an ASGI server. The example uses Uvicorn. The commands
below assume those are installed and the password file does not yet exist.

```sh
(umask 077 && python3 -c 'from pathlib import Path; import secrets; Path(".postgres-password").open("x").write(secrets.token_urlsafe(32))')
docker compose up --wait
python3 -m pytest -q
python3 -m shadowswap.seed
```

The seed creates one million orders by default. It refuses to overwrite
existing data. Use `--rows` to choose a different size on a fresh table.
For the larger baseline, seed a separate schema in the same database.

```sh
python3 -m shadowswap.seed --benchmark --rows 10000000
```

This creates `benchmark.orders` and keeps `public.orders` intact.
The database listens on `127.0.0.1:55432`. Keep the password file with the
local volume. Use `docker compose stop` to stop the demo without deleting it.

## Run a migration

From the project root, use `python3 -m shadowswap --help`. The CLI connects
to this project's local Compose database. For example, given a fresh
disposable table named `scratch.orders` with an integer primary key `id`,
these commands widen the key and show the saved result.

[Try the crash and recovery walkthrough](docs/TRY_CLI.md) to create two
disposable tables, inspect progress, kill just the copier halfway, resume
one run and abort the other.

```sh
python3 -m shadowswap run scratch orders id --batch-size 5000
python3 -m shadowswap status scratch orders
```

Use `amount` in place of `id` to widen an ordinary integer column on a
fresh copy. The batch size defaults to 5,000. The command checks space
and dependencies, creates the shadow, installs the mirror, copies in
committed batches, analyzes, verifies and swaps. A successful swap leaves
the original at `orders__old` with writes blocked. Keep it for recovery.
Use fresh migration metadata that supports the `swapped` phase.

### Optional backfill throttling

Add `--throttle` to `run` or `resume`. The setting applies to that
invocation. By default the copier starts the next batch immediately.

The CLI times each batch through commit. A batch taking at most 20 ms
needs no pause. Above that, the copier sleeps for the excess time, up
to 100 ms. A batch that needed a lock or deadlock retry requests the
full 100 ms before continuing. For example, a 50 ms batch yields a
30 ms pause. The checkpoint is durable and row locks are released
before the pause. The session guard still excludes other migrations.

This is a local heuristic for 5,000-row batches. Slow I/O, waiting on
locks and a busy host can all extend batch time. It cannot determine
the cause or guarantee a latency target. App request logs are used only
to evaluate the result.

### Inspect or recover an interrupted run

The CLI prints the run ID after shadow creation. `status` works during
copying and lists active and finished runs for the table. The checkpoint
`last_key` is the last scanned primary key. It can have gaps.

Substitute the UUID from `status` for `RUN_ID`. Choose one recovery action
after the previous migration process has stopped.

```sh
python3 -m shadowswap status scratch orders RUN_ID
python3 -m shadowswap resume scratch orders RUN_ID
python3 -m shadowswap abort scratch orders RUN_ID
```

- `resume` finishes setup if needed, continues copying from the checkpoint,
  verifies the data again and swaps. If the swap already committed, it
  checks both table identities and leaves the live table in place.
- `abort` removes the saved migration's pre-swap objects and keeps the
  original table and its writes. It refuses a committed swap.

After a lost reply, check the saved run before starting another migration.
The older `shadowswap.recovery resume` command validates a mirror or
finishes installing it. Use `shadowswap resume` to finish the migration.

## Watch live traffic

In one terminal, start the monitor from the project root. Open
[the dashboard](http://127.0.0.1:8765/) in your browser.

```sh
python3 -m uvicorn shadowswap.dashboard:app --host 127.0.0.1 --port 8765
```

In another terminal in the same directory, start the workload.

```sh
python3 -m shadowswap.load --workers 4
```

Four connections run continuously. Ctrl+C stops new work and lets in-flight
queries finish, which can take time if a lock is blocking them. Use
`--operations 200` to limit the total requests across all workers.

**This changes data.** Each worker reads a random seeded order, adds a cent
to a random seeded order, inserts a new order, then deletes only that new
order. Stopping mid-cycle can leave a logged insert in place. Use
`--benchmark` to target `benchmark.orders` instead of `public.orders`.

Every successful change commits with a receipt in `load_writes` in the
same schema. The run ID is the filename stem of `runs/<run_id>.jsonl`.
Each line records one client outcome. Confirmed writes include the
physical table's `table_oid`. A crash may leave a receipt without
a client event. Check receipts before retrying uncertain writes. Files and
receipts grow throughout a run.

Automatic preparation stays enabled. For a standalone read, insert,
update or delete that hits PostgreSQL's cached result type change, the
generator retries once after the connection is idle. It reuses the
arguments and operation key and bypasses the stale plan for that execution.
The original error is in `retry_error` and counts in error totals even
after success. The final `status` describes the logical request. Latency
includes the retry. Other errors, caller-owned transactions, missing rows
and uncertain commit outcomes receive no automatic retry.

The dashboard follows the most recently written run. Counts and latency
summaries cover the selected window. Each chart point groups requests by
the second they completed. Gaps mean there were no completions. Pausing
the view leaves the workload running.

## Repeat the baseline

Use the unchanged 10M-row seed in `benchmark.orders`. Stop any separate load
generator before the experiment. The benchmark supplies its own traffic.
Leave room for the source, a second copy, the rewrite, indexes and WAL.

```sh
python3 -m shadowswap.baseline
```

Each of three trials creates a new schema with a copy of the rows, primary
key and independent ID sequence. Four clients share an arrival rate of 100
requests per second. After 10 seconds a separate connection changes
`amount` from integer to bigint. Scheduling continues for 10 seconds after
the ALTER returns, then the clients finish any queued requests.

Find the local data in `runs/baseline_<id>/`. Each trial has a JSONL file of
requests, a JSON timing report and a CSV of committed writes. `results.json`
collects the reports and `summary.csv` compares the trials. Times ending
in `_ns` are nanoseconds from the trial start. `latency_ms` includes queue
time, and `no_completion_ms` is the largest gap between consecutive client responses, including errors.

The runner checks all final rows against the seed and the receipts before
removing its own trial tables. A failed check retains that trial for
inspection. The original table never receives workload traffic from this
command.

## Compare ALTER with the full throttled migration

Use the same untouched seed and run only this workload.

```sh
python3 -m shadowswap.end_to_end --column id
```

One process alternates plain ALTER and `shadowswap run ... orders id
--throttle` three times each. Every trial gets its own 10M-row copy,
independent sequence and `VACUUM ANALYZE` before traffic. Both paths
widen `id` from integer to bigint by default. Use `--column amount`
to repeat the earlier regular-column benchmark. Four workers share 100 scheduled
requests/s, with ten seconds of traffic on either side of the operation.

On identity copies the baseline uses one ALTER TABLE statement with
`ALTER COLUMN id TYPE bigint, ALTER COLUMN id SET NO MAXVALUE`. The
copied sequence can otherwise keep its old integer ceiling. After traffic
the runner checks the owned sequence, next generated ID and inserts
through 2,147,483,649 on each disposable copy.

See `runs/e2e_<column>_<id>/results.json` and the per-trial logs. Operation time
includes any ALTER lock retries or the entire CLI invocation through
swap and exit. Total trial time also includes setup, traffic before and
after, draining, verification and cleanup. The two checks of the original
seed are outside individual trial times. Both methods sample waiting
DDL locks every 50 ms during traffic and cleanup in `locks.jsonl`.

If the CLI reports a lock timeout, the runner reads the saved state.
It permits up to two resumes of the same mirroring run on the original
OID. The traffic and operation clock keep running. Other failures stop
the experiment. The runner never reverses a committed swap.

The p99 uses nearest rank for requests scheduled during the operation,
including queue time even if a response arrives after cutover. The stall
is the largest gap between consecutive responses across the traffic log.
The error counts include recovered attempts. Failed requests count final
outcomes. Only verified copies are removed. If a trial fails, inspect its
logs and migration status before taking further action.

## Verify a backfilled run

For a retained migration, run `python3 -m shadowswap status SCHEMA TABLE`
to find its run ID. Once the copier has finished and released its guard,
substitute those three values in the command below.

```sh
python3 -m shadowswap.verify SCHEMA TABLE RUN_ID
```

The verifier reacquires the migration guard and checks the tables and
mirror. A single PostgreSQL query compares every column of every row
at one snapshot. Columns need PostgreSQL equality support. A mismatch
exits with a failure status and reports missing, extra and different
row counts plus the first affected key. It leaves the data, triggers
and checkpoint alone. Rerun verification after any repair or restart.

## Repeat the backfill trial

With the same untouched 10M-row seed, run one trial in a fresh schema.

```sh
python3 -m shadowswap.backfill_trial
python3 -m shadowswap.backfill_trial --throttle
```

The runner installs the mirror, starts the same four-client workload and
waits 10 seconds before copying batches of 5,000 rows. Traffic continues
for 10 seconds after backfill. The timer includes batch commits and
retries. Setup, final checks and cleanup happen outside that timer.
Each command uses a separate copy. The report's `p99_during_ms` uses
nearest rank over requests scheduled during copying. It includes time
waiting for a worker, even if the response arrived after copying ended.
`requested_pause_ms` sums planned sleeps. Actual elapsed time can differ.

After traffic drains, the runner checks client confirmations against
database receipts and compares every ID and amount in both tables. A
successful run removes its trial schema and leaves `results.json`,
`traffic.jsonl` and `receipts.csv` in `runs/backfill_<id>/`. The trial
never swaps tables.

To measure the same workload with the copier idle, pass the report from
that run. Replace the example folder with the one the runner printed.

```sh
python3 -m shadowswap.backfill_trial --control-for runs/backfill_90a575bc04bd/results.json
```

The control creates another 10M copy and installs the same triggers.
It schedules the same number and mix of requests in the same time window.
Random IDs can differ. Compare `slowest_during.latency_ms` in the two
reports. The control checks confirmed writes against receipts and live
rows. Its shadow only contains trigger writes, so a full comparison
applies only to the backfill run.

## Week 1 baseline results

On PostgreSQL 16.15 in local Docker, the three completed trials had a
median gap of **8.031 seconds** between responses. Each ran on a separate
10M-row copy. All 6,292 confirmed writes matched their receipts.

| Trial | Outcome | ALTER time | Longest response gap |
| --- | --- | ---: | ---: |
| 1 | Completed | 7.627 s | 7.594 s |
| 2 | Excluded after five 150 ms lock timeouts | — | — |
| 2b | Fresh-copy rerun of trial 2 | 8.058 s | 8.031 s |
| 3 | Completed | 8.535 s | 8.515 s |

Trial 2 never changed the column type. Its request log and 885 verified
receipts were retained locally. The server recorded the waiting ALTER
but did not identify the blocking process. A separate controlled test
reproduced all five timeouts with autovacuum as the confirmed blocker.
That test cannot identify the original blocker. Trial 2b succeeded on its
first lock attempt. Each completed trial logged four prepared-query errors.
See the [lock investigation](docs/INTERVIEW.md#trial-2-lock-investigation).

See [progress](PROGRESS.md) and [design notes](docs/INTERVIEW.md) for
verification results and trade-offs.
