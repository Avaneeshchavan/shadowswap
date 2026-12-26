# ShadowSwap interview notes

## Week 1, Step 1 — a real database connection

**Decision.** Run PostgreSQL 16 locally in Docker and test through
`shadowswap.db.connect_demo()`. A real connection exercises port mapping,
login and SQL. It requires Docker and a running container, so this test has
more setup than a mock.

**Example.** In `tests/test_connection.py`, Python sends the integer 500
as a query parameter. PostgreSQL stores it in a temporary table. After
`commit()`, the same connection starts a new transaction and reads the row.
`fetchone()` returned `(500,)`, a tuple with one value. The connection
closes when the `with` block ends.

**What failed and why.** Before the connection module existed, pytest could
not import it. After adding it, the connection was refused on port 55432.
Starting the Compose service and waiting for its health check fixed that
failure. A real login and query then passed on PostgreSQL 16.15. We have no
migration performance numbers yet.

### Likely interview questions

**Why use two ports?** The host connects to 127.0.0.1 on port 55432.
Docker forwards it to port 5432 in the container. This leaves the usual
host port available for other projects.

**Why run a Python test after the database health check?** The health check
asks whether the server accepts connections from inside the container.
The Python test also checks the host route, credentials, selected database,
server version and the ability to create a temporary table, write and read.

**What does committing prove here?** A new transaction in the same session
can read the row. The temporary table lasts until that session closes. A
fresh connection could not see it. This test says nothing about crash
recovery or the survival of ordinary tables after restarting the container.

## Week 1, Step 2 — one million orders

**Decision.** In `shadowswap/seed.py`, `main()` opens one transaction through
`connect_demo()`. It calls `seed_orders()` to create the table and insert all
rows. The connection commits on success. This is safe for a fresh table with
no app traffic. Later, copying a live table will use small transactions so
writers spend less time waiting.

**Example.** PostgreSQL generates numbers from 1 through 1,000,000 in order.
For number 50, the insert supplies only the amount, 500 cents. PostgreSQL
assigns the ID using the new identity sequence. We read back (50, 500).
The relationship between ID and amount is only a rule for this seed.

**Evidence.** One local command took 2.47 seconds including Python startup
and commit. The table and indexes totaled 58,777,600 bytes. A fresh connection
checked all 1,000,000 rows and found zero incorrect amounts. This measures
initial setup. We haven't measured an ALTER TABLE or app latency.

**Failure checks.** The first test failed to import the missing seed module.
After implementation, the tests in `tests/test_seed.py` passed in a separate
schema that rolls back after each test. The second seed attempt refused to
touch an existing order whose amount had been changed to 777 cents.

### Likely interview questions

**Why generate the rows inside PostgreSQL?** Python sends one insert query.
The database produces the values locally, avoiding a round trip per row.
This works because the data is synthetic.

**Why let PostgreSQL generate IDs?** Normal inserts advance the sequence.
In the three-row test, the next insert got ID 4. Supplying IDs by hand
could leave the sequence behind. An identity sequence can also have gaps.

**Why reject a second seed attempt?** Replacing the table could erase app
writes. A plain CREATE TABLE fails if the name is taken. The CLI reports
that error and leaves the data alone.

### Scaling the seed

The original table was small enough that the rewrite might be hard to see.
We added `--rows` and seeded `benchmark.orders` separately with `--benchmark`.
Ten million rows took 17.72 seconds to seed in one local run. PostgreSQL
reported 587,218,944 bytes including indexes. A full check found zero
incorrect amounts. The original million rows were unchanged. Whether the
larger table produces a visible pause still needs measurement.

**Why limit the row count?** Each amount is ten times the row number.
The seed rejects values that would overflow the integer amount column.

## Week 1, Step 3 — traffic and confirmed writes

**Example.** Operation 2 of the 20-request run increased order 510103 from
5,101,030 to 5,101,031 cents. In `shadowswap/load.py`, `update_order()`
uses UPDATE RETURNING to get the new amount and stores it in `load_writes`
in the same transaction. A receipt is keyed by run ID and operation number.
The client records success only after commit returns.

**Checks.** Ten reads and ten updates finished with zero database errors.
All ten successful updates matched receipts. All one million amounts matched
the starting amounts plus committed increments. In a separate test, a
duplicate receipt caused the entire update to roll back. Review also caught
missing rows absent from the summary. They now have their own count and test.

**Why keep a connection open?** Repeating queries lets psycopg prepare them.
Changing the amount type on a temporary table in the same session gave zero
errors in one experiment. Changing it from a second session on PostgreSQL
16.15 reproduced SQLSTATE `0A000` on the first prepared read and update.
The cached result expected integer and the query now returned bigint.
The next two operations succeeded. Only the successful update had a receipt.
This was an isolated type change, not a table swap.

**Why two logs?** The database record survives a client crash after commit.
The JSON lines record client timings and failures, even when the transaction
rolls back. If confirmation is lost, check the database record before trying
again. A blind retry can add another cent.

**What do timings include?** Update latency includes the receipt insert and
commit. Client file output and pacing are outside the timer. A single worker
can show a pause but cannot measure concurrent throughput during the pause.

## Week 1, Step 4 — concurrent writes and latency

**Why separate connections?** Each worker sends one request at a time on
its own long-lived connection. Queries from different workers can overlap
and each session can prepare queries. The file lock only guards the output
line. It does not surround database work.

**How can we check a delete?** In `shadowswap/load.py`, `write_order()`
uses RETURNING to capture the deleted row. In the four-worker run,
operation 9 inserted order 1,000,001 for 7,704 cents. Operation 13 deleted
it. Both receipts exist. Their operation numbers identify requests within
that run and do not establish commit order across workers.

**What did we measure?** Over about 64 seconds on the demo table there
were 4,719 reads, 4,719 updates, 4,718 inserts and 4,717 deletes. All 14,154
write events matched receipts. Adding committed increments to the seed,
including inserts and excluding deleted IDs, matched all 1,000,001 remaining
rows. This checks the workload before the migration experiment.

**Bugs caught.** A run ending after an insert left holes below the maximum
ID. A second run could pick a deleted ID. Reads and updates now stay below
the first workload insert. A blocked update also needs a chance to finish
when the generator stops. A lock test confirmed its receipt survived and
the worker started no further request.

**How does a freeze show up?** `Monitor.snapshot()` in
`shadowswap/dashboard.py` reads the local log while PostgreSQL is busy.
It groups requests by completion second. The p95 value is the smallest
latency covering at least 95 percent of that group's requests. During
a stall the graph shows a gap. After release, slow requests appear in
the second they finish. The peak shows outliers that p95 can hide.

## Week 1, Step 5 — the plain ALTER baseline

**Experiment.** PostgreSQL 16.15 in local Docker. Each trial copied ten
million rows from benchmark.orders into a fresh schema with its own primary
key and identity sequence. A separate connection changed amount from
integer to bigint. The seed and its ID sequence stayed unchanged.

| Trial | ALTER | Slowest request | Longest response gap | Errors | Confirmed writes |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 7.627 s | 7.588 s | 7.594 s | 4 | 2,064 |
| 2b | 8.058 s | 8.023 s | 8.031 s | 4 | 2,096 |
| 3 | 8.535 s | 8.510 s | 8.515 s | 4 | 2,132 |

**How did you avoid understating the freeze?** In `shadowswap/baseline.py`,
`traffic()` scheduled one request every 10 ms across four connections,
independently of previous completions. The trial queues received 762, 806
and 854 requests during the respective ALTER calls. A loop that waits for
each reply before scheduling the next request skips work during a freeze.
This measurement problem is called coordinated omission.

**Example.** Trial 3, read 1006 waited 8,472.895 ms for dispatch. The call
itself took 2.633 ms. `timed_request()` measured 8,475.528 ms from the
scheduled start. Measuring only the call would hide most of the wait.

**Why are the columns different?** ALTER time includes lock acquisition and the client call through
commit. The slowest request includes its queue wait and can end in an error.
The response gap is the largest interval between consecutive completions
across all workers, including error replies. None measures exact lock hold
time. The three runs describe one laptop and one workload.

**What failed?** Trial 2 timed out acquiring a lock five times. No blocker
was visible in the later lock snapshot. Its table was still integer, so it was excluded
and replaced with a fresh trial 2b. The runner now records failed attempts
and allows more backoff, keeping the lock timeout at 150 ms. All three
successful ALTER calls acquired their locks on the first attempt. Each
run logged four SQLSTATE 0A000 errors because prepared queries expected the
old result type. No failed request was counted as a confirmed write.

**How did you check correctness?** Matched successful write events to
receipts, checked seeded amounts plus committed increments, and compared
surviving inserts against the rows outside the seed range. All 6,292 writes
matched, with no final-row discrepancies. The online path still needs the
same experiment.

### Trial 2 lock investigation

**Did autovacuum block trial 2?** The original blocker is unknown. The
PostgreSQL 16.15 logs from December 26, 2026 identify PID 60981 as the
waiting ALTER. It timed out at 11:05:23.843, 11:05:24.108, 11:05:24.468,
11:05:24.926 and 11:05:25.480 UTC. The statement had a 150 ms lock timeout.
SQLSTATE `55P03` identifies a lock failure, not the holder.

The retained logs contain no blocker PID for those waits. The same server
reported `log_lock_waits = off`, `deadlock_timeout = 1s` and
`log_autovacuum_min_duration = 10min`. A shorter automatic vacuum could
leave no log entry. The lock snapshot came after the waits and the
disposable table has since been removed. See the PostgreSQL references on
[logging](https://www.postgresql.org/docs/16/runtime-config-logging.html)
and [current locks](https://www.postgresql.org/docs/16/view-pg-locks.html).

**What did the follow-up experiments establish?** Both used separate
10M-row copies and were excluded from the baseline.

- In a replay with four clients, the ALTER succeeded immediately on its
  first attempt. The observer first saw autovacuum holding a lock on the
  copy after the ALTER had finished.
- For a controlled check without application traffic, we waited for
  automatic vacuuming to start on a new copy, then tried the ALTER five
  times with the same 150 ms timeout. All five returned `55P03`. During
  each wait, `pg_blocking_pids(64787)` identified PID 64982. The worker
  held `ShareUpdateExclusiveLock` on the same table where the ALTER
  requested `AccessExclusiveLock`. Its backend type was `autovacuum worker`
  and its phase was `scanning heap`. This establishes the cause only for
  the controlled check.

**How would you identify a future blocker?** Use a separate connection
while the ALTER is waiting. Join the PIDs returned by
[`pg_blocking_pids`](https://www.postgresql.org/docs/16/functions-info.html#FUNCTIONS-INFO-SESSION)
to `pg_stat_activity` and `pg_locks`. Match the table OID and check the
granted flag. A process ahead in the wait queue can also block a request.
Record the timestamp, relation, lock modes, waiting PID and blocking backend
type before the timeout expires.

## Week 2, Step 1 — read-only preflight

**Decision.** In `shadowswap/preflight.py`, `preflight()` looks up the
schema and table, checks the target type and returns the name of the
single integer primary key. It reads the key's column numbers from
[`pg_constraint`](https://www.postgresql.org/docs/16/catalog-pg-constraint.html)
and matches them to columns in
[`pg_attribute`](https://www.postgresql.org/docs/16/catalog-pg-attribute.html).
The left joins keep the table visible when a column or key is missing,
so each refusal can explain what went wrong.

**Example.** With transaction read-only mode on, checking `amount` on
`preflight_test.orders` returned `id`. Checking `price` reported a missing
column. Rows stayed `(1, 10), (2, 20), (3, 30)` and the identity sequence's
`(last_value, is_called)` stayed `(3, true)`.

**Tests.** The first test failed to import the missing module. The first
key lookup passed that test but failed all seven refusal cases. After
adding the checks, `tests/test_preflight.py` passed all nine cases,
including an empty table with key `ref` in a different schema. The full
suite passed 32 tests in 2.21 seconds.

### Step 1 quiz — passed

1. What does getting `id` back when we check `amount` tell us about those two columns?
2. Why not use `SELECT * FROM orders LIMIT 1` to find the primary key?
3. What breaks if the key is `(id, region)` and we use only `id` to identify a row?

The catalogs tell us that `id` is the primary key even on an empty table.
With a composite key, `(1, 'US')` and `(1, 'EU')` could both match one
update. Resuming with `id > 1` could also skip the second row. A primary
key enforces uniqueness, but updates can still change its value. Guard
against key changes before relying on a checkpoint.

## Week 2 — planned decisions and interview questions

**Why copy in primary-key order?** A stable key lets the next batch start
after the last completed key. Save the checkpoint and copied rows in one
transaction so a crash cannot advance progress past missing rows. Test
nonconsecutive keys and gaps.

**Why isn't ignoring duplicate IDs enough?** A delete can remove the
shadow row after the copier reads an old value. Then there is no duplicate
to stop a stale insert. Test both orders of that race and verify a newer
update also survives. Keep the copier's lock timeout shorter than the
deadlock check and retry the entire batch if it cannot get a lock.

**Why recheck before swapping?** Dependencies can appear after preflight.
Check again under the final lock. Refuse unsupported dependencies to avoid
leaving them attached to the retired table. The online path has no
benchmark results yet.

**Open swap decision.** When autovacuum holds a conflicting lock, test
how the swap's `lock_timeout` should compare with `deadlock_timeout`.
Confirm the blocker during the wait and compare outcomes before choosing
a setting in the swap lesson. The backfill rule stays unchanged.
