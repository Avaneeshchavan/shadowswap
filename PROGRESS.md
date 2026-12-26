# ShadowSwap progress

## Week 1, Step 4 — concurrent traffic and live latency

**Quiz 4 passed.** Separate connections allow overlap. Delete receipts
let us check for reappearing IDs. No completions means no latency sample.

### Done

- Committed Step 3 and verified GitHub main at 07ee8db.
- Added continuous traffic with four independent connections by default,
  an optional total operation limit and logged inserts, updates and deletes.
  Existing receipts keep their update history.
- Ran four workers for about 64 seconds on public.orders. The 18,873 requests
  produced 14,154 writes. Every successful write matched its receipt.
  Rebuilding expectations from the seed and receipts gave zero mismatches.
  One inserted row was still present at shutdown. The table held 1,000,001
  rows. Benchmark data was untouched.
- Verified the live monitor at [localhost](http://127.0.0.1:8765/) on desktop
  and mobile. Checked pause, resume, time windows, series and error filtering.
  The 5-minute view shows the full recorded run. Launch commands are in README.
- All 18 tests passed, including repeated workloads, a blocked worker at
  shutdown, missing completions during stalls and partial log records.

### Next and open issues

Next, measure plain ALTER TABLE on fresh copies of the 10M dataset
under traffic. No migration has run on the benchmark yet. Receipts and log
files grow with traffic. Ctrl+C drains in-flight queries. A hard kill can
leave a stale .active marker, and the dashboard will report no completions.
This workload deletes its own inserts. The specific race with deleting an
old row during copying still needs a dedicated migration test.

## Week 1, Step 3 — load generator

**Quiz 3 passed.** A blind retry with a new operation key can apply an
increment twice. Reusing the original receipt key rolls back the duplicate.

### Done

- Published Steps 1 and 2 in the public GitHub repository
  [shadowswap](https://github.com/Avaneeshchavan/shadowswap) through b5b156c.
- Ran `python3.13 -m shadowswap.load --operations 20` on public.orders. The
  ten updates matched ten committed receipts. A full check found zero wrong
  amounts after accounting for the increments. The original seed formula
  alone no longer describes public.orders. The 10M benchmark remains fresh.
- The final suite passed 11 tests. Forced a receipt failure and verified
  rollback. Count missing rows separately from database errors. A separate
  test reproduced prepared-query failures after a type change.

## Week 1, Step 2 — one million orders

**Quizzes 1 and 2 passed.** Commit each lesson after its quiz.

### Done

- Ran `python3.13 -m shadowswap.seed` once on a fresh database. The command
  created public.orders in 2.47 seconds. PostgreSQL reported 58,777,600 bytes
  for the table and its indexes. This was a single local run.
- Verified 1,000,000 rows, IDs 1 through 1,000,000, zero mismatched amounts
  and identity sequence last value 1,000,000 from a separate connection.
- A rerun refused with exit status 1 as intended. All three tests passed.
  Rechecked the demo rows and sequence after the rerun and tests. No changes.
  The isolated tests left no seed_test schema behind.
- Added configurable seed sizes. Seven tests passed. Ran
  `python3.13 -m shadowswap.seed --benchmark --rows 10000000` in 17.72 seconds.
  Verified ten million rows in benchmark.orders and one million in public.orders,
  both with zero incorrect amounts. Keep the larger table for the baseline
  and demo. Neither table needs reseeding.

## Week 1, Step 1 — local connection

- Started the existing local postgres:16 image with Docker Compose. PostgreSQL
  reported 16.15. The database is shadowswap on 127.0.0.1 port 55432.
- Used existing Python 3.13.9, psycopg 3.3.6 and pytest 8.4.2. Nothing installed.
  The local setup uses the postgres admin role. App permissions are untested.
- Observed the connection test fail before the module existed, then fail with
  connection refused before startup. After startup the test passed. Read 500
  after commit and separately checked that a new session saw no temporary table.

### Repeat locally

From the project root with Docker running and the existing image available,

```sh
docker compose up --pull never --wait
python3.13 -m pytest -q
```

Use `docker compose stop` to stop this demo and keep its volume.
The ignored `.postgres-password` file already exists here. Keep it with the
local volume. The image uses it when creating a fresh database. Changing the
file later does not reset the password inside an existing database.

Only for a fresh checkout with no existing database or password file, create
the local password once before starting Docker Compose.

```sh
(umask 077 && python3.13 -c 'from pathlib import Path; import secrets; Path(".postgres-password").open("x").write(secrets.token_urlsafe(32))')
```

On a new database, run `python3.13 -m shadowswap.seed` once after starting
Docker Compose. The current database is already seeded.
