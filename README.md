<p align="center">
  <img src="shadowswap/web/mark.svg" width="64" alt="">
</p>

<h1 align="center">ShadowSwap</h1>

<p align="center">
  Widen a PostgreSQL column from <code>integer</code> to <code>bigint</code> while reads and writes continue.
</p>

<p align="center">
  <a href="https://github.com/Avaneeshchavan/shadowswap/actions/workflows/ci.yml"><img src="https://github.com/Avaneeshchavan/shadowswap/actions/workflows/ci.yml/badge.svg?branch=main" alt="ShadowSwap CI on main"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-086655" alt="MIT license"></a>
</p>

<p align="center">
  <a href="#quick-start">Live demo</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#benchmarks">Benchmarks</a> ·
  <a href="#cli">CLI</a> ·
  <a href="#limits">Limits</a>
</p>

A direct `ALTER TABLE` can block readers and writers while PostgreSQL rewrites a table.
ShadowSwap builds a second table in small batches, keeps it current with triggers,
then takes exclusive locks to switch the names in one transaction.

**The tradeoff on 10 million orders** — a shorter pause for clients, a longer migration.
These are medians from three local trials per method widening the identity key.

![Median longest response gap fell from 7.42 seconds to 228 milliseconds. Median migration time rose from 7.46 to 80.24 seconds.](docs/identity.png)

> [!NOTE]
> ShadowSwap is a local experiment. It has not been tested in production.
> Use disposable tables. Reads and writes can still wait during cutover.

## Quick start

Use macOS or Linux with Python 3.12+, `venv` and Docker running with Compose v2.
The first run needs access to PyPI and the PostgreSQL 16 image.

```sh
git clone https://github.com/Avaneeshchavan/shadowswap.git
cd shadowswap
./demo
```

The demo opens a dashboard, creates 50,000 orders and starts four workers.
Click **Kill copier** during backfill. Watch the confirmed write count grow
while the checkpoint stays put. Click **Resume migration** to finish.

![Live demo after killing the copier at key 35,900. Traffic continues and Resume migration is available.](docs/demo.jpg)

<!-- Demo video: add the recording link here when available. -->

In the run above, **2,437 writes committed while the copier was down**.
After the swap, all 8,473 confirmed writes matched the database receipts
and final contents.

<details>
<summary>Run unattended or inspect the results</summary>

```sh
./demo --kill --headless --rows 2000
```

The copier stops halfway and resumes after four seconds. A successful run
prints `No mismatches.` and saves the report, traffic log and receipts in
`runs/demo_<id>/`. The live graph shows only the selected time window.

The demo uses its own database, port and password. It ignores `SHADOWSWAP_DSN`.
If the browser stays closed, open the URL printed in the terminal.
**Ctrl+C** ends the whole demo and removes its database.

</details>

## Architecture

![Application writes reach orders and its mirror in the same PostgreSQL transaction. The copier backfills locked batches and saves checkpoints. After verification both tables are locked and swapped.](docs/architecture.svg)

**Two paths keep the shadow current.** A PostgreSQL trigger mirrors inserts,
updates and deletes in the application's transaction. The Python copier
locks source rows in primary key order and fills gaps. An existing key on
the shadow wins, so a batch cannot overwrite a newer mirrored value.

**A crash leaves a restart point.** The copied rows and last scanned key
commit together. A replacement worker reads that checkpoint from PostgreSQL.
The trigger stays active even when the copier is offline.

**Cutover is atomic.** After `ANALYZE`, ShadowSwap compares every row in one
snapshot. Under both table locks it checks dependencies, owners and old
snapshots again. It hands off ID generation, restores index and constraint
names, renames both tables and records `swapped` in one transaction.
The original remains at `orders__old` with writes blocked.

## Benchmarks

PostgreSQL 16.15 in Docker · 10 million rows per copy · four clients · 100 scheduled requests/s.
Each pair ran direct ALTER first, then ShadowSwap with `--throttle`.

Each cell shows **median / worst** over three runs. Maxima are independent.

| Column | Method | Response gap (ms) | Request p99 (ms) | Migration (s) |
| :-- | :-- | --: | --: | --: |
| `id` | ALTER | 7416.33 / 7586.31 | 7341.65 / 7511.96 | 7.46 / 7.63 |
| `id` | ShadowSwap | **227.81** / 586.86 | **56.79** / 637.83 | 80.24 / 81.33 |
| `amount` | ALTER | 7468.91 / 7841.87 | 7390.65 / 7768.40 | 7.52 / 7.89 |
| `amount` | ShadowSwap | **205.82** / 212.44 | **51.15** / 55.32 | 79.86 / 89.45 |

The **response gap** is the longest interval between responses across all clients.
**p99** includes queue time for requests scheduled during the migration.
The worst ShadowSwap ID run reached 637.83 ms p99. The spike occurred
before cutover and its cause is unknown.

All **45,369 confirmed writes** across six ShadowSwap runs matched.
Across both methods, 53 cached-plan errors recovered on one retry.
One benchmark needed manual cleanup after a successful swap.

[All 12 trials and excluded pilots](docs/BENCHMARKS.md) · [Reproduce the benchmarks](docs/LOCAL.md#compare-alter-with-the-full-throttled-migration)

## CLI

Install from the repository root.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install .
shadowswap --help
```

With `SHADOWSWAP_DSN` unset, follow the [local Compose setup](docs/LOCAL.md#run-locally).
To use a different disposable PostgreSQL database, supply a connection URI
or keyword string through `SHADOWSWAP_DSN`. Blank or invalid settings stop
the command. Keep the same target for inspection and recovery.

For a fresh `public.orders` table with an integer primary key named `id`, run

```sh
shadowswap run public orders id --batch-size 5000 --throttle
shadowswap status public orders
```

If interrupted, stop the old worker and check `status`. Replace `RUN_ID`
with the UUID it reports and choose one action.

| Command | Behavior |
| :-- | :-- |
| `shadowswap resume public orders RUN_ID --throttle` | Continue from the checkpoint or confirm the committed swap. |
| `shadowswap abort public orders RUN_ID` | Remove migration objects before cutover. Refuse a committed swap. |

Never switch back blindly. Writes accepted after cutover belong to the promoted table.

[Practice recovery](docs/TRY_CLI.md) · [Run the tests and workload](docs/LOCAL.md)

## Limits

- **Table shape.** One ordinary table, a single `integer` primary key and an `integer` target column. Simple serial and identity keys are supported.
- **Dependencies.** ShadowSwap refuses partitioning, inheritance, foreign keys in either direction, dependent views, existing user triggers, publications, nondefault grants and row-level security.
- **Concurrency.** One migration per table. Mirroring adds work to writes and blocks primary key changes and `TRUNCATE`. Each swap lock wait is limited to the smaller of 150 ms and half `deadlock_timeout`. Retries and queuing can extend client latency.
- **Visibility.** Cutover requires matching owners and `pg_read_all_stats` visibility. Long transactions can prevent it. Clients may encounter serialization or cached-plan errors. The demo's retry logic belongs to its load generator.
- **Storage.** Allow space for another table, indexes, WAL and temporary work. The estimate uses twice the current relation size. Check free space on a custom target before confirming.
- **Scope.** Tests used a local PostgreSQL 16 administrator role. Restricted roles, replicas and failover remain unverified.

[Detailed compatibility notes](docs/LOCAL.md#compatibility) · [MIT license](LICENSE)
