# ShadowSwap

Widen a PostgreSQL `integer` column to `bigint` while the application keeps
reading and writing. ShadowSwap copies rows in batches, mirrors concurrent
writes with triggers, then switches table names in one transaction.

On 10 million orders, widening the identity key reduced the median longest
gap between responses from **7.42 s to 228 ms**. The migration itself took
**80.24 s versus 7.46 s** for a direct `ALTER TABLE`. [See all results](#benchmarks).

**This is a local experiment. It has not been tested in production.**
Use disposable tables. The final swap still needs exclusive locks.

## Quick start

On macOS or Linux, start Docker with Compose v2 and have Python 3.12+
with `venv` available. The first run needs PyPI and the PostgreSQL 16 image.

```sh
git clone https://github.com/Avaneeshchavan/shadowswap.git
cd shadowswap
./demo
```

The demo creates a private virtual environment, a disposable database and
50,000 orders. Four workers generate traffic. Open the printed URL if the
latency graph doesn't open automatically.

1. Click **Kill copier** during the copy. The checkpoint stops advancing
   while the app continues to write.
2. Click **Resume migration**. The copier reads its last committed key
   from PostgreSQL. Watch for **Verified · id is bigint**.
3. Press **Ctrl+C** to close the graph and remove the demo database.
   Logs stay in `runs/demo_<id>/`. Pressing Ctrl+C earlier ends the entire demo.

For an automated crash and recovery without a browser, run
`./demo --kill --headless --rows 2000`. The demo uses its own credentials
and ignores `SHADOWSWAP_DSN`.

### Demo video

<!-- Replace the next paragraph with the demo video link or GitHub attachment. -->
Recording pending. In one [live demo](docs/INTERVIEW.md#week-4-step-2--one-command-crash-demo),
the copier stopped at key 35,900. Another 2,437 writes committed before
resume. All 8,473 confirmed writes matched after cutover.

## How it works

```mermaid
flowchart TD
    App[Application] -->|Reads and writes| Live["orders • integer ID"]
    Live -->|Trigger mirrors each write| Shadow["orders__shadow • bigint ID"]
    Live -->|Lock a batch of rows| Copier[Python copier]
    Copier -->|Copy rows| Shadow
    Copier -->|Commit with the batch| State[Run ID and last key]
    State -.->|Resume| Copier
    Shadow --> Check[Analyze and compare both tables]
    Check --> Swap[Lock both tables and swap in one transaction]
    Swap --> New["orders • bigint ID"]
    Swap --> Old["orders__old • writes blocked"]
```

- **Copy.** A session lock admits one migration per table. PostgreSQL runs
  the mirror trigger inside each application write. If the copier dies,
  the trigger keeps running. Each batch locks source rows and commits
  the copied rows and checkpoint together.
- **Verify.** After `ANALYZE`, a single snapshot compares every row and
  column. The trigger stays active while verification runs.
- **Swap.** With both tables locked, ShadowSwap rechecks dependencies,
  ownership and possible old snapshots. It hands off ID generation,
  restores index and constraint names, renames the tables and records
  `swapped` in the same transaction.

## Benchmarks

Three pairs per column on one local PostgreSQL 16.15 instance in Docker.
Each pair ran direct `ALTER` first, then ShadowSwap with `--throttle`,
on separate, freshly analyzed copies of 10 million rows. Four workers
shared 100 scheduled requests/s across reads, updates, inserts and deletes.
Traffic started 10 seconds before each operation and continued for 10 seconds afterward.

Each cell shows **median / worst** across three runs. The worst value
in each column can come from a different run.

| Column | Method | Response gap (ms) | Request p99 (ms) | Operation (s) |
| --- | --- | ---: | ---: | ---: |
| `id` | ALTER | 7416.33 / 7586.31 | 7341.65 / 7511.96 | 7.46 / 7.63 |
| `id` | ShadowSwap | 227.81 / 586.86 | 56.79 / 637.83 | 80.24 / 81.33 |
| `amount` | ALTER | 7468.91 / 7841.87 | 7390.65 / 7768.40 | 7.52 / 7.89 |
| `amount` | ShadowSwap | 205.82 / 212.44 | 51.15 / 55.32 | 79.86 / 89.45 |

**Response gap** is the longest interval between consecutive responses
across all workers. **p99** measures individual requests scheduled during
the operation, including time waiting for a worker. **Operation** measures
ALTER through commit or the full migration CLI through exit. Setup,
post-run verification and cleanup are outside that timer.

- [Identity key](docs/INTERVIEW.md#six-measured-runs) · 38,090 requests,
  28,558 verified writes. ShadowSwap run 2 had a 637.83 ms p99 and a
  1,080.15 ms slowest request. The spike preceded cutover. Its cause is
  unknown. The baseline also reset the sequence maximum in the ALTER.
  All six copies generated IDs through 2,147,483,649.
- [Regular column](docs/INTERVIEW.md#three-alternating-pairs-on-10m-rows) ·
  38,947 requests, 29,200 verified writes. Autovacuum delayed `ANALYZE`
  in ShadowSwap run 2. In run 3, cleanup of the benchmark schema timed
  out after verification. Manual cleanup brought the full trial to 151.39 s.

Across these 12 completed trials, **zero requests failed and zero writes
mismatched**. The load generator recovered 53 cached-plan errors with
one retry each. Two [lock-wait pilots](docs/INTERVIEW.md#full-migration-benchmark--pilot-runs)
and a [sequence-limit pilot](docs/INTERVIEW.md#the-pilot-caught-a-sequence-limit)
are excluded. These measurements describe one machine and workload.

[Reproduce both comparisons](docs/LOCAL.md#compare-alter-with-the-full-throttled-migration)

## Use the CLI

Install from the checkout in a Python 3.12+ virtual environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install .
shadowswap --help
```

With `SHADOWSWAP_DSN` unset, use the [local Compose setup](docs/LOCAL.md#run-locally)
from the repository root. For another disposable PostgreSQL 16 database,
supply a PostgreSQL connection URI or keyword string through `SHADOWSWAP_DSN`
in your environment. Keep it out of command history and version control.
A blank value or connection failure stops the command.

For a fresh `public.orders` with an integer primary key named `id`, run

```sh
shadowswap run public orders id --batch-size 5000 --throttle
shadowswap status public orders
```

After an interruption, stop the old copier, check `status` on the same
database and use the reported UUID in place of `RUN_ID`. Choose **one** action.

- `shadowswap resume public orders RUN_ID --throttle` continues from
  PostgreSQL's checkpoint or confirms an already committed swap.
- `shadowswap abort public orders RUN_ID` removes migration objects
  before cutover. It refuses a committed swap. New writes go to the
  promoted table, so switching back to `orders__old` could lose them.

[Practice kill, resume and abort](docs/TRY_CLI.md) · [Run tests and local experiments](docs/LOCAL.md)

## Limits

- **Schema.** One ordinary table with one `integer` primary key and an
  `integer` target. Simple serial and identity keys are supported.
  Partitions, inheritance, foreign keys in either direction, dependent
  views, existing user triggers, publications, nondefault grants and
  row-level security are refused. [Detailed restrictions](docs/LOCAL.md#v1-limits)
- **Writes and locks.** Mirroring adds work to each write and blocks key
  changes and `TRUNCATE`. Each swap lock wait is bounded by the smaller
  of 150 ms and half `deadlock_timeout`. Retries and queued work can
  make a request take longer. There is no uptime guarantee.
- **Snapshots and clients.** The migration needs matching table owners
  and `pg_read_all_stats` visibility. Long transactions can prevent
  cutover. Clients may see serialization or cached-plan errors. The
  benchmark's retry logic belongs to its load generator.
- **Storage.** The estimate allows twice the size of the table and indexes.
  WAL and temporary space vary. For a custom target, check the server's
  free space before confirming. The retired table remains on disk.
- **Test coverage.** Tests used local PostgreSQL 16 with an administrator
  role. Restricted roles, replicas, failover and production workloads
  remain unverified.

## License

[MIT](LICENSE)
