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

## Week 2, Step 2 — read-only dependency checks

**Example.** In a scratch schema, `preflight()` returned `id` for
`orders.amount`. We then added `payments.order_id REFERENCES orders(id)`
and a payment for order 2. In
[`pg_constraint`](https://www.postgresql.org/docs/16/catalog-pg-constraint.html),
`conrelid` identified `payments` and `confrelid` matched the object ID of
`orders` (19376 in this run). The check refused the incoming foreign key.
The payment still matched order 2 for 20 cents. The sequence stayed at 3.

**Decision.** Check the whole table in the same catalog query. A swap
changes which object the name points to. An existing foreign key or
view can keep pointing at the original object. For views, follow the
[rewrite rule's dependencies](https://www.postgresql.org/docs/16/catalog-pg-depend.html).
Check user triggers separately from PostgreSQL's internal triggers.

For v1, refuse privileges that differ from the
[PostgreSQL defaults](https://www.postgresql.org/docs/16/functions-info.html)
on the table, any column or an owned sequence. A revoked grant that
restores the defaults passes. Refuse row-level security settings and
policies, even when a policy is currently inactive.

**Evidence.** Step 1 accepted the incoming foreign key. After fixing that,
ten more refusal tests failed until the remaining checks were added.
All 11 refusal cases compared the rows, schema and sequence before and
after in read-only mode. A view on a different schema's `orders` did
not block this table. All 44 tests passed in 2.45 seconds.

### Step 2 quiz — passed

1. In the payments example, which table does each of `conrelid` and `confrelid` identify?
2. Why not check only dependencies on `amount` when widening that column?
3. What breaks if every row is copied correctly but row-level security is off on the replacement table?

The child declares the key and the parent is the referenced table. A
swap replaces the entire table, so even dependencies on other columns
matter. Losing row filtering could expose another tenant's orders.

### Extra dependency tests

The materialized view test already passed. Both partition tests refused
the table but gave a generic error. Now each names the partition issue.
Preflight initially accepted a published table and both sides of ordinary
inheritance. Check both parent and child IDs in
[`pg_inherits`](https://www.postgresql.org/docs/16/catalog-pg-inherits.html).
An inherited child can contain rows a standalone replacement would omit.

Use [`pg_publication_tables`](https://www.postgresql.org/docs/16/view-pg-publication-tables.html)
to include explicit, schema-wide and database-wide publications. Explicit
membership can stay with the retired table. Broad publications can pick
up the new shadow as well. Tests created publications inside transactions
that rolled back. They checked membership without starting replication.
All 28 preflight tests passed and the full suite passed 51 in 2.57 seconds.

## Week 2, Step 3 — disk space estimate

**Decision.** In `shadowswap/disk.py`, `estimate_extra_bytes()` runs preflight
and doubles [`pg_total_relation_size`](https://www.postgresql.org/docs/16/functions-admin.html#FUNCTIONS-ADMIN-DBSIZE).
One share budgets the shadow table, TOAST and indexes. The other is a
rough allowance for wider values, temporary work, writes and WAL. The
original already occupies space. The estimate cannot guarantee peak usage.

**Example.** The benchmark table used 362,602,496 bytes and its indexes
used 224,632,832 bytes. Twice their sum gives an estimated 1,174,470,656
additional bytes (1,120.06 MiB). The demo estimate was 112.75 MiB.
`demo_free_bytes()` reads available bytes on the Compose database volume.
Both estimates fit at check time. This check assumes the project's
single-volume layout and reserves no space.

**Failure checks.** The first test failed to import the missing module.
`check_space()` stops even one byte short. A missing or unreadable
measurement requires an explicit yes. Blank input, refusal or EOF stops
the check. A second session blocked the size query. The 150 ms lock
timeout triggered a rollback, the previous timeout was restored, and a
retry succeeded after the blocker committed. The database connection
closes before the CLI can ask for input. All 60 tests passed in 3.23 seconds.

### Step 3 quiz — passed

1. What does each half of the extra space estimate cover?
2. Why not check free space in the Mac project folder?
3. What breaks if the size query holds its table lock while waiting for confirmation?

Budget one indexed copy and headroom on the database volume. The plan
uses direct trigger writes, so it assumes no separate change log.

**Lock check.** In one local read-only transaction, `pg_locks` showed
no lock on `public.orders` or its primary index after the size call
returned. A subsequent `SELECT id FROM public.orders LIMIT 1` retained
`AccessShareLock` on both. A waiting exclusive request can then hold up
later app queries. An old snapshot can also delay vacuum cleanup.

## Week 2, Step 4 — one migration per table

**Decision.** `migration_guard()` in `shadowswap/guard.py` opens a fresh
PostgreSQL session for each run. It calls
[`pg_try_advisory_lock`](https://www.postgresql.org/docs/16/functions-admin.html#FUNCTIONS-ADVISORY-LOCKS)
with a ShadowSwap identifier and the table's object ID. A second process
gets an immediate refusal. An in-memory Python lock would only coordinate
threads in one process.

The [session lock](https://www.postgresql.org/docs/16/explicit-locking.html#ADVISORY-LOCKS)
survives a commit or rollback. A session can reacquire its own lock, so
sharing one session across runs would defeat the guard. Use the yielded
connection for the run, with explicit transactions for each batch. Stop
if that connection is lost. Normal application queries do not request
the advisory lock and remain free to read and write.

**Example.** In a two-process check, `pg_locks` showed the first session
held the advisory lock for `guard_walkthrough.orders` (OID 21299 in this
run). The second run was refused. An app connection committed an update
to order 2 from 20 to 777 cents. The first process exited without running
Python cleanup. A new session acquired the guard and read back 777.
This demonstrates lock release after disconnect. Recovering migration
progress will need persistent checkpoints.

**Tests.** The first test failed to import the missing guard. All seven
guard tests then passed, covering contention, commit and rollback, same
names in different schemas, app writes, failures, disconnects and missing
tables. The full suite passed 67 tests in 3.07 seconds.

### Step 4 quiz — passed

1. How could the app update order 2 while a second migration was refused?
2. Why not use a transaction-level advisory lock for a migration that commits each batch?
3. What breaks if two migration runs share one PostgreSQL session?

The app writes without requesting our advisory lock. A transaction lock
would leave a gap between batches. A shared session could reacquire the
same lock and let both runs in. Each run needs its own session.

## Week 2, Step 5 — creating the empty shadow

**Decision.** `create_shadow()` in `shadowswap/shadow.py` checks disk
space before taking a source read lock. `require_guard()` checks the
current table ID against the session's advisory lock. This catches a
different table taking the old name. Repeat preflight, copy the definition
with [`LIKE INCLUDING ALL`](https://www.postgresql.org/docs/16/sql-createtable.html)
and widen only the empty copy. A name collision stops creation.

**IDs before swap.** The live table supplies every new ID. Later, mirror
and copy the same ID explicitly, using
[`OVERRIDING SYSTEM VALUE`](https://www.postgresql.org/docs/16/sql-insert.html)
for an always-generated identity. The identity copy has its own unused
sequence. A serial test initially showed that the shadow could consume
live IDs. `_detach_serial_default()` removes the copied key default in the
creation transaction and refuses unsupported sequence dependencies.

**Handoff plan.** While writes are paused, check the largest stored ID
and the live sequence state, including whether the sequence has been
called. For ordinary ascending IDs, if 42 was issued and deleted and
the largest remaining ID is 40, continue at 43. Plan to restart the
shadow identity sequence or transfer the serial sequence's ownership
and default. Verify the next insert and the widened sequence's range
in the swap lesson. No handoff runs during shadow creation.

**Evidence.** The first test failed to import the missing module. A
forced lock conflict later triggered one rollback and retry. The 150 ms
timeout stayed local to the transaction. A failed type change rolled
back both the shadow and its identity sequence. All 12 shadow tests
passed and the full suite passed 79 in 3.73 seconds.

**Example.** A separate app session updated order 2 and kept its
transaction open. Creation finished with zero shadow rows and a
`bigint` amount. The original amount stayed `integer`. The update
committed at 777 cents. The live sequence stayed at `(3, true)`, the
shadow sequence at `(1, false)`, and the next live insert got ID 4.

### Step 5 quiz — passed

1. When the live table gives a new order ID 4, what ID should the mirror write and which sequence should advance?
2. Why not use only `MAX(id) + 1` to choose the next ID at swap time?
3. What breaks if a serial shadow keeps the copied default and an insert omits the ID?

Only the source generates ID 4. Mirror that exact value. A delete or
rollback can leave the highest issued value above every stored ID.
Check sequence state as well as stored IDs. An accidental default on
the serial copy could consume another live ID and mismatch the rows.

## Week 2, Step 6 — mirror triggers

**Example.** Order 2 started at 20 cents and the shadow was empty.
In `tests/test_triggers.py`, an app update to 777 created the shadow row.
Another update changed that row to 778. A plain UPDATE on an empty
shadow would silently affect zero rows. The row trigger uses
[`ON CONFLICT`](https://www.postgresql.org/docs/16/sql-insert.html) on
the primary key to insert or update the full writable row. The source
supplies the ID. Only a delete uses the old key to remove a row.

**Atomicity.** Both tables change in the app transaction. Another
connection could not see uncommitted mirror writes. Rolling back a mix
of inserts, updates and deletes restored both tables. A failed shadow
constraint also rolled back the live update. A changed key raises an
error. [TRUNCATE fires statement triggers](https://www.postgresql.org/docs/16/sql-createtrigger.html),
so it has a separate guard.

**Safe removal.** `install_triggers()` and `remove_triggers()` each use one
transaction under the table guard. Keep the returned object IDs and
definitions for removal. Tests caught an unsafe cleanup when a replacement
trigger kept its OID but called another function. Cleanup now refuses
changes, preserves unrelated triggers and can be repeated. If the
function has another dependent, both trigger drops roll back. The
in-memory record still needs durable storage for crash recovery.

### Trigger installation and autovacuum

**Experiment.** On local PostgreSQL 16.15, `deadlock_timeout` was 1 s.
The opt-in tests use disposable 200,000-row tables with slower vacuum
settings on those tables alone. The observer matched `pg_blocking_pids`,
`pg_locks`, `pg_stat_activity` and `pg_stat_progress_vacuum` during
each wait. [CREATE TRIGGER](https://www.postgresql.org/docs/16/explicit-locking.html)
requested `ShareRowExclusiveLock` while the worker held
`ShareUpdateExclusiveLock` on the same relation.

An initial 1,500 ms probe acquired the lock in 968.7 ms. It finished
before the threshold, so we slowed the scratch scan further. In the
repeat, PID 61022 waited behind worker 61242. With a 150 ms timeout the
statement failed with `55P03` in 159.8 ms and the worker kept scanning.
With 1,500 ms it acquired the lock in 1,014.2 ms. The server logged
automatic cancellation of that worker at block 118 of 885. Timings
include the client call and rollback. Neither probe left a trigger.

**Decision.** A long wait can interrupt maintenance and delay later
writers. [Anti-wraparound vacuum](https://www.postgresql.org/docs/16/routine-vacuuming.html#AUTOVACUUM)
is exempt from automatic interruption. For trigger installation and
removal use the smaller of 150 ms and half the session's deadlock
timeout, rounded down to milliseconds. Refuse a setting too small for
a positive timeout. Roll back and retry only lock failures, up to ten
attempts. This limits individual waits. A long blocker can exhaust the
attempts. The swap needs its own experiment.

In a separate run, the actual installer (PID 61006) waited behind
autovacuum worker 61004. Five attempts timed out. Installation then
succeeded, an update to order 2 mirrored 777 cents and removal succeeded.
No application session was canceled.

**Test history.** The missing module failed first. The insert-only
version failed four tests for updates, deletes, rollback and key changes.
Five more cases caught installation on a mismatched or populated shadow.
The final suite passed all 101 tests in 99.44 seconds including 20 regular
trigger tests and both opt-in probes. The installer test verified a
completed vacuum in `pg_stat_all_tables`. These runs used the local admin
role. Restricted app roles and recovery after a crash remain untested.

### Step 6 quiz — passed

1. When order 2 has never been copied, how does its first update reach the shadow?
2. Why not raise the installation timeout above `deadlock_timeout` to get past autovacuum?
3. What breaks if abort cleanup trusts trigger names alone?

An upsert inserts a row that the copier has yet to reach. Short lock
waits limit how long writers queue behind each attempt. Checking the
installed definitions and IDs protects unrelated replacement triggers.

## Week 2, Step 7 — migration state and recovery

**Decision.** In `shadowswap/state.py`, `record_shadow()` writes one run
ID, the source and shadow names and object IDs, the target and key columns,
and the first phase. `change_phase()` records the two triggers and their
function, including definitions and trigger enablement. The state change
and the DDL share a [transaction](https://www.postgresql.org/docs/16/tutorial-transactions.html).
A local file written after commit could leave an installed mirror without
a recovery record.

| Saved phase | Recovery action |
| --- | --- |
| `shadow_ready` | Check the two tables and install the missing mirror. |
| `mirroring` | Recheck identities, definitions and schema. Keep the existing rows and checkpoint. |
| `detached` | Finish abort only. Writes may have stopped reaching the shadow. |
| `aborted` | Repeating this abort leaves later runs alone. |

**Checkpoint.** `last_key` begins at NULL so zero and negative keys are
valid. `save_progress()` requires the guarded transaction and checks the
previous key. It cannot commit on its own. A test wrote a single fixture
row and key 1, then killed the process either side of commit. Both were
absent before commit and present after it. Step 8 repeats the experiment
with the real copier.

**Failure checks.** The first test found no state table. The next tests
caught a stale phase and a replacement shadow with matching columns.
Forcing the state write to fail rolled back both triggers and the function.
An unmarked copy of the state table also fooled an early abort check.
The tool now checks the table marker. The local admin is trusted, and
the marker does not protect against deliberate metadata edits.

**Process test.** The first pause signal shared a buffered stream with
the disk estimate, causing two timeouts. A separate pipe now tells the
test exactly when to kill the worker. Ten cases cover interrupted shadow
creation, installation, checkpoint and abort, plus recovery from committed
phases. A dependent view forced cleanup to roll back, leaving the live
mirror working. No test terminated an app session. All 25 recovery
tests passed. The full run including both autovacuum probes passed
126 tests in 89.25 seconds.

**Walkthrough.** In `recovery_walk.orders`, the test killed worker 15271
with SIGKILL (exit -9). Updating order 2 from 20 to 777 cents still
reached the shadow. A fresh process called `resume()` in
`shadowswap/recovery.py` and kept shadow OID 34177 and all three mirror
object IDs. A live insert got ID 4. Another process called `abort()`.
It verified ownership and removed the triggers, function and shadow in
one transaction with restrictive drops. The source retained all four
rows, including `(2, 777)` and `(4, 40)`. This was a disposable schema.

### Step 7 quiz — passed

1. How did order 2 reach the shadow while the Python process was dead?
2. Why not infer copy progress from the largest ID in the shadow?
3. What breaks if trigger installation commits before the migration record is updated?

PostgreSQL keeps mirroring writes after a worker dies. A newly inserted
high ID could make a nearly empty shadow appear complete. Only the
copier advances the checkpoint. Committing trigger definitions and
metadata together avoids orphaned triggers and duplicate installation.

## Week 2, Step 8 — batched backfill

**Decision.** Once the mirror is active, `backfill()` in
`shadowswap/backfill.py` takes the largest live key as the upper bound
for this pass. Inserts beyond that point already reach the shadow by
trigger. A restart can take a fresh upper bound. Each `copy_batch()`
checks the guarded run and mirror, then locks the next source rows in
primary-key order with `FOR SHARE` (originally `FOR UPDATE`). A gap in
the keys costs no extra batch. The app can still change rows outside
the batch.

**Example.** The app updates IDs 1 and 2 before the first batch scans
them. Both are already mirrored, so `ON CONFLICT (id) DO NOTHING` inserts
zero rows. The checkpoint still advances to 2. The next batch copies
ID 5. An insert of ID 1,000,001 between batches reaches the shadow
immediately and leaves the checkpoint at 5. Other unique violations
fail the batch.

**Two forced races.** In `tests/test_backfill.py`, a test-only check on
the shadow pauses the copier after reading order 1 at 10 cents. A second
session deletes it or changes the amount to 777. The test observes the
lock wait with `pg_blocking_pids()` and releases the pause. Both tests
ran against the same three versions of the copier.

| Copier behavior | Delete test | Update test |
| --- | --- | --- |
| Unlocked read and overwrite on conflict | Failed, resurrected (1, 10) | Failed, shadow held 10 |
| Unlocked read and ignore primary-key conflicts | Failed, resurrected (1, 10) | Passed, shadow held 777 |
| Lock source rows and ignore primary-key conflicts | Passed, row absent | Passed, shadow held 777 |

A delete leaves no duplicate key. Holding the source row lock until
commit ensures the waiting delete fires its trigger after the copy.
Two more tests let the app lock first. After it committed, the copier
skipped the deleted row and preserved the new amount in the update case.

**Two-row conflict.** The app updates 2, then 1. The copier locks 1,
then waits on 2. The test observed both wait directions. The copier uses
the smaller of 150 ms and half its session's `deadlock_timeout` per lock
wait. On a lock timeout it releases the entire batch before backing off.
The test paused the first scheduled 200 ms backoff to inspect both
committed app writes and a NULL checkpoint. One retry scanned 1, 2 and
5 and inserted only 5. The app needed no retry. The retry limit is ten
attempts, and this test assumes the app uses the demo's deadlock timeout.

**Crash boundary.** `save_progress()` and the shadow inserts share the
transaction. Forcing a checkpoint constraint failure left no copies.
The recovery tests killed a Python worker after saving key 1, immediately
before or after commit. Before commit, both the copy and checkpoint
disappeared. After commit, both survived. A new guarded session completed
the remaining rows in either case. The mirror stayed active.

### Original 10M-row trial with FOR UPDATE

`python3.13 -m shadowswap.backfill_trial` created a fresh copy of
`benchmark.orders` on PostgreSQL 16.15 in Docker. Four workers scheduled
100 total requests/s with automatic prepared statements enabled. The
mirror ran through 10 seconds of warmup, copying and 10 more seconds
of traffic. The backfill timer includes lock waits and commits. It
excludes setup, verification, cleanup and any swap.

| Measurement | Observed |
| --- | ---: |
| Elapsed time for 2,000 batches of 5,000 rows | 58.190 s |
| Source rows scanned | 10,000,000 at 171,850/s |
| Rows inserted by the copier | 9,999,036 at 171,833/s |
| Rows already mirrored when visited | 964 |
| Backfill lock retries during the trial | 0 |
| Requests scheduled during copy / total | 5,819 / 7,820 |
| Slowest request scheduled during copy | 225.504 ms |
| Slowest request overall, during cooldown | 263.630 ms |
| App errors / unmatched write receipts | 0 / 0 |
| Missing / extra / different rows | 0 / 0 / 0 |

Latency runs from scheduled arrival through completion. Update 5,845
took 38.435 ms waiting and 187.070 ms in service. Update 7,301 was
scheduled after the copy finished and had the overall maximum. These
durations do not identify the cause of either delay.

All 5,864 confirmed writes matched the database receipts. There were
1,956 inserts and 1,952 deletes, leaving four extra live orders. The
largest key when copying began was 10,000,249. Receipts 1,001 and 1,005
show that order being inserted and then deleted. The last scanned key
was 10,000,000. After traffic drained, a full join compared every ID and
amount in one snapshot. Each table held 10,000,004 rows. The runner
checked the seed and sequence before and after, then removed the trial
schema. Local evidence is in `runs/backfill_add3b235d93a/results.json`,
`traffic.jsonl` and `receipts.csv` in the same folder.

The full suite passed 140 tests in 86.06 seconds with both opt-in
autovacuum probes enabled.

### Step 8 quiz — passed

1. Why not rely on `ON CONFLICT (id) DO NOTHING` alone when order 1 is deleted?
2. The app locks 2 first and the copier locks 1 first. How can both finish when each needs the other row?
3. What breaks if a batch commits its checkpoint at 5 and crashes before committing the copied rows?

A delete can leave a free key for a stale insert. In the two-row test
the copier timed out first, released its locks and retried. The retry
loop originally caught lock acquisition failures (`55P03`) alone. The
verification lesson adds backfill retries for detected deadlocks
(`40P01`). Saving key 5 separately could make recovery
skip every uncommitted row through 5.

### Step 8 follow-up — choosing a row lock

The original copier used `FOR UPDATE` to keep each source row stable
through the insert and checkpoint. It also blocked apps taking shared
row locks. `copy_batch()` only reads the source, so the design's
`FOR SHARE` is sufficient. Both modes allow a plain read and block a
delete or an update to `amount`. A copier using `FOR KEY SHARE` would
allow that update. See the [PostgreSQL 16 row lock conflict table](https://www.postgresql.org/docs/16/explicit-locking.html#LOCKING-ROWS).

In `tests/test_backfill.py`, `paused_copy()` holds the copier just
before its shadow insert. With the original lock, both shared reads
failed immediately with `55P03` using `NOWAIT`. With `FOR SHARE`,
both the app's `FOR SHARE` and `FOR KEY SHARE` read 10 cents while
the copy was paused. The delete and update tests observed the writer
waiting on the copier. All 41 backfill and recovery cases passed,
including the opposite lock order, the two-row clash and crash recovery.
This demonstrates compatibility. The traffic benchmark uses ordinary
reads and cannot isolate the effect of this lock change.

### Three 10M backfills with FOR SHARE

Each run used PostgreSQL 16.15 in Docker, a fresh 10M copy, four
workers, 100 arrivals/s, prepared statements enabled and batches of
5,000. The timer covers backfill through commit. Each run had 10 seconds
of traffic on either side. The earlier `FOR UPDATE` trial is separate.

| Run | Copy time | Scanned/s | Inserted/s | Requests | Confirmed writes | Final rows per table |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 53.972 s | 185,281 | 185,264 | 7,398 | 5,546 | 10,000,000 |
| 2 | 55.466 s | 180,289 | 180,272 | 7,548 | 5,660 | 10,000,004 |
| 3 | 56.117 s | 178,198 | 178,181 | 7,612 | 5,708 | 10,000,004 |
| Median | 55.466 s | 180,289 | 180,272 | 7,548 | 5,660 | 10,000,004 |
| Worst performance | 56.117 s | 178,198 | 178,181 | — | — | — |

Each trial committed 2,000 batches with zero lock retries. Across all
three, 16,914 writes matched receipts out of 22,558 total requests.
No requests failed. A full join after each drain found zero missing,
extra or different rows. Before and after each run, the seed and its
identity sequence passed the unchanged-source check.

**Comparison method.** `shadowswap.backfill_trial --control-for` uses
the backfill report's start and end offsets on another fresh 10M copy.
Triggers remain enabled while the copier is idle. Controls validate live
data and write receipts. Their shadows only contain mirrored writes.
The same arrival times and action mix apply, with random order IDs.
The windows contain requests scheduled at or after the start and before
the end. Latency includes time waiting for dispatch. The 99th percentile
uses the nearest rank within each window. Summary rows take the median
and maximum of each column across runs.

| Pair | Scheduled per window | Peak with copy | Peak idle | p99 with copy | p99 idle |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 5,397 | 142.58 ms | 183.11 ms | 40.11 ms | 13.32 ms |
| 2 | 5,547 | 251.33 ms | 342.73 ms | 91.01 ms | 75.44 ms |
| 3 | 5,611 | 162.94 ms | 203.45 ms | 73.63 ms | 7.47 ms |
| Median | 5,547 | 162.94 ms | 203.45 ms | 73.63 ms | 13.32 ms |
| Worst latency | — | 251.33 ms | 342.73 ms | 91.01 ms | 75.44 ms |

The slowest single request was in the control in every pair, yet p99
was higher during every copy. For the worst control delete, 243.45 ms
of the 342.73 ms elapsed before dispatch. The worst backfill update
waited 112.09 ms before dispatch and spent 139.23 ms in service.
The slowest request across the three complete backfill runs took
255.23 ms in run 1's cooldown. Three pairs on one machine cannot
establish the cause of a spike. Pair 2's control ran about ten hours
after its backfill when work resumed. Host load could have changed.

All six logs were checked against their receipts and all three pairs
matched on scheduled times and operation types. The controls also had
22,558 requests, 16,914 confirmed writes and zero errors. The six
trial schemas were removed. Local `runs/step8_pairs_90a575bc04bd/comparison.csv`
lists the source folders, window counts and timings. The default suite
passed 141 tests in 12.77 s and skipped two opt-in vacuum probes.

## Swap plan — design only

1. **Analyze and verify before pausing writes.** After backfill, run
   [ANALYZE](https://www.postgresql.org/docs/16/sql-analyze.html) on
   the populated shadow outside the exclusive lock. Keep the mirror
   active, use short lock waits and retry on lock contention. Compare all
   keys and values in one consistent snapshot under live traffic. Stop on
   any difference. Do the expensive scan outside the exclusive lock.
2. **Acquire locks and repeat the safety checks.** Keep the session guard.
   In one short transaction lock the live table first, then the shadow,
   in [ACCESS EXCLUSIVE mode](https://www.postgresql.org/docs/16/explicit-locking.html).
   Recheck the run, both object IDs, dependencies, sequence and exact
   triggers. Protect the new table's OID too, since the name will point
   to a different object at commit. Abort the attempt if anything changed.
3. **Hand off IDs and names together.** While writes are fenced, take
   the sequence and table checks below, detach the mirror, retire the old
   table and promote the shadow. Restore original constraint and index
   names before commit. Guard the retired table against writes.
   Record the completed phase and both table identities in that same
   transaction. Leave deletion of the retired table to later cleanup.
4. **Reconcile after commit.** Check the live OID, sequence ownership,
   generated IDs and application receipts. Acknowledged writes must be
   present exactly once. Keep an unexplained outcome available for
   inspection and stop automatic cleanup.

**Planner statistics test.** In `tests/test_shadow.py`, the populated
three-row shadow had no entries in `pg_stats` before manual analysis.
Afterward, both `id` and `amount` had statistics and `reltuples` was 3.
At swap time, observe the shadow OID's statistics before the exclusive
lock request, then verify those statistics belong to the promoted table.
Test the call order even if autoanalyze has already run.

**Names and application compatibility test.** Record original names and
match index and constraint definitions to the copies. Refuse ambiguous
matches or unexpected objects. Move colliding names on the retired
objects to unused names in the same transaction. A [constraint rename](https://www.postgresql.org/docs/16/sql-altertable.html)
also renames its backing index. Handle standalone indexes separately.
The second `tests/test_shadow.py` probe used a fresh shadow. Its
`ON CONFLICT ON CONSTRAINT orders_pkey` failed with an undefined object.
After restoring names in a rollback-only test, the upsert updated order
1 to 777. Both the primary key and its index were named `orders_pkey`,
the standalone index was `orders_by_amount` and the check constraint
kept `positive_amount`. Neither test swaps tables. The future integration
test must repeat the same app statement against `orders` before and
after commit, check the resulting table OID and compare all original
names and definitions. On rollback, verify the old names still work.

**Open timeout decision.** Even waiting for the exclusive lock can queue
later reads and writes. Test a short candidate (the smaller of 150 ms
and half `deadlock_timeout`) against a longer wait on an isolated table
with observed regular autovacuum. Compare queue latency, failures, retries
and whether vacuum finished. Repeat with a long app transaction. Capture
blocking PIDs and lock modes. Roll the entire attempt back on timeout
and back off outside the transaction. Bound retries and never cancel
the app. A [lock timeout](https://www.postgresql.org/docs/16/runtime-config-client.html#GUC-LOCK-TIMEOUT)
applies per acquisition, so measure the total pause separately.
The trigger experiment is evidence for a candidate only. Choose the swap
setting after this test. [Anti-wraparound vacuum](https://www.postgresql.org/docs/16/routine-vacuuming.html#AUTOVACUUM)
is exempt from ordinary automatic interruption.

**ID handoff.** For ascending, increment-one IDs, take the greater of the
next safe sequence value and one above the highest stored ID. Respect
`is_called`, empty tables and reserved cache values. For example, when
ID 10 was issued then rolled back and 9 is the largest row, continue at
11. Fence concurrent sequence allocation or refuse unsupported direct
sequence consumers. For serial, remove the retired default and transfer
the original sequence's default and ownership. For identity, keep the
shadow's own sequence and restart it at the safe value. Prefer
[transactional restart](https://www.postgresql.org/docs/16/sql-altersequence.html)
because [setval survives rollback](https://www.postgresql.org/docs/16/functions-sequence.html).
Test cached sessions, unused sequences, manual high IDs, deletion,
rollback, ownership after cleanup and the first ID above 2,147,483,647
when widening the key. Check the sequence's data type and limits too.

**Waiting writers.** An earlier writer must finish with its mirror
before the exclusive lock is granted. Queue fresh inserts, updates and
deletes during the swap. Check their actual destination after both
commit and rollback, including the table OID, receipts and retired data.
Keep automatic prepared statements enabled. Test existing and fresh
connections and transactions with old snapshots. Record client errors
such as the baseline's `0A000` separately. A lost reply needs receipt
reconciliation before any retry.

**Crash at commit.** Kill the worker before the renames, between them,
just before commit and after the server commits but before the client
knows. On disconnect, uncommitted DDL, checkpoint and transactional
sequence changes roll back together. A replacement worker must reacquire
the guard and read the run by ID, then check both table OIDs. Resume
or abort only a verified pre-swap state. If the swap committed, keep the
promoted table live even if the client saw a disconnect. Never swap back
automatically. A disagreement between metadata and objects requires
investigation.

### Follow-up quiz — passed

1. Why not use `FOR KEY SHARE` in the copier if the app only changes `amount`?
2. ID 10 was issued and rolled back. The largest stored ID is 9. Which ID should the next insert get after the swap, and why?
3. What breaks if the worker loses the commit reply and immediately swaps the tables back?

`FOR KEY SHARE` allows a non-key update during copying. `FOR SHARE`
keeps that write ordered with the copy. A rolled-back `nextval` still
uses ID 10, so the next ordinary ID is 11. After a lost commit reply,
check the phase and table identities first. Switching back after a
successful swap could hide every new write on the promoted table.

## Week 3, Step 1 — verification under live writes

**Decision.** Use `shadowswap/verify.py` to check the guarded run, both
table identities, schema and active mirror before scanning. Acquire
short-timeout `ACCESS SHARE` locks while checking names and reading
the tables. Ordinary app writes can continue. The verifier checks the
trigger definitions again before returning success. It keeps the
mirroring phase and the existing checkpoint. Repeat after a restart
or repair. A past result cannot certify a later database state.

**One snapshot.** A [single SELECT](https://www.postgresql.org/docs/16/transaction-iso.html#XACT-READ-COMMITTED)
joins all live and shadow rows by primary key. A write and its mirror
commit together. Separate reads could see opposite sides of that commit.
The full join keeps rows present on just one side. A NULL key indicates
which side is missing. For matching keys,
[`ROW(...) IS DISTINCT FROM ROW(...)`](https://www.postgresql.org/docs/16/functions-comparisons.html#ROW-WISE-COMPARISON)
compares all values including generated columns. Two NULLs match.
A NULL and an empty string differ. PostgreSQL must have a suitable
equality comparison for each column. Query errors stop verification.
Only counts and the smallest mismatched key come back to Python.

**Planted errors.** `tests/test_verify.py` first failed on a missing
module. After implementation, it checked each fault separately and
then all three together. Every damaged copy raised `VerificationError`.

| Shadow change | Live / shadow | Missing | Extra | Different | First bad ID |
| --- | ---: | ---: | ---: | ---: | ---: |
| None | 3 / 3 | 0 | 0 | 0 | — |
| Change order 2 from 20 to 999 | 3 / 3 | 0 | 0 | 1 | 2 |
| Remove order 5 | 3 / 2 | 1 | 0 | 0 | 5 |
| Add order 99 | 3 / 4 | 0 | 1 | 0 | 99 |
| All three | 3 / 3 | 1 | 1 | 1 | 2 |

The combined test checked the damaged rows afterward to prove the
verifier left them available for inspection. The CLI returned a failure
status for a mismatch at key zero. A busy shadow forced rollback and
backoff. During backoff the app immediately acquired an exclusive lock
on the source, proving verification released it.

**Live trial.** On a fresh copy of `benchmark.orders`, the tool widened
`amount` on the shadow, installed the mirror and backfilled in batches
of 5,000. Four app workers then scheduled 100 requests/s for 10 seconds
before verification, throughout the call and for 10 seconds afterward.
The first comparison matched 10,000,001 rows per side in 2.468 seconds.
During that call, 64 inserts, 60 updates and 63 deletes started and
finished. The slowest request scheduled in that window took 8.398 ms
including queue time. Across the entire trial the peak was 179.182 ms
during warmup. Both tables contained 10,000,000 rows at the second
comparison after traffic drained. Both snapshots had zero discrepancies.
All 2,247 requests succeeded. All 1,683 confirmed writes matched their
receipts. The seed and its sequence passed both checks. The runner
removed the trial schema. See `runs/verify_3080ab7b3431/results.json`,
`traffic.jsonl` and `receipts.csv` locally.

**Deadlock correction.** In `tests/test_backfill.py`, the first run
failed with a genuine `40P01` after the copier had inserted two rows
and written key 2. Both sessions held shared locks on a disposable
probe table and tried to upgrade them. PostgreSQL rejected the copier's
upgrade immediately. The normal short lock timeout was still in force.
The test now checks that the transaction is idle at backoff, the two
copied rows and checkpoint are absent and the app's update to 555
survived. One retry committed the two rows and key 2. Backfill opts
into [complete transaction retries](https://www.postgresql.org/docs/16/mvcc-serialization-failure-handling.html)
for `40P01` in addition to `55P03`. Ten attempts total, with delays
starting at 200 ms and capped at one second. An unknown commit outcome
still stops the operation.

All 158 tests passed in 121.94 seconds with both existing autovacuum
probes enabled. The verification and test schemas were gone afterward.

### Week 3, Step 1 quiz — passed

1. Why not compare only the row counts when both tables have three rows?
2. What breaks if verification reads the live table, an app update commits, and then verification reads the shadow in a new snapshot?
3. PostgreSQL reports a deadlock after the checkpoint update. Why must the copier retry the entire batch?

Equal counts can hide stale amounts or a missing row offset by an
extra one. The join compares actual values at one snapshot, so a commit
between scans cannot create a false mismatch. A deadlock victim loses
both the inserts and the checkpoint. Retrying the checkpoint alone
would skip uncopied rows.

## Week 3, Step 2 — swap Part 1

**Transaction.** In `shadowswap/swap.py`, `swap()` analyzes and verifies
while the mirror is active. The guarded transaction locks the source,
then the shadow. It checks both OIDs, run and mirror, guards the new OID,
hands off the key, restores names and replaces mirroring with a trigger
that rejects writes to the retired table. Both renames and the `swapped`
phase commit together. Find a finished run by its ID. Use fresh disposable
schemas only. The old state table's phase constraint was not upgraded.

**ID handoff.** For ordinary ascending IDs issued through inserts,
`_handoff_id()` fences the sequence before reading its last reserved
value. An uncalled sequence can still issue that value. Otherwise move
past it. Also move past the largest stored key. Use transactional RESTART.
Serial moves the original sequence's ownership and default. Identity
keeps the shadow's sequence. Direct use of sequences by other consumers
is outside this exercise.

**Failure between renames.** In `tests/test_swap.py`, the first test
failed initially because the module was absent. With generated 1 and
manual 50, the test saw restart value 51 and both renamed source and
unpromoted shadow inside the transaction. Division by zero forced rollback.
From a separate connection the named upsert returned the original OID,
the next insert got 2, and the mirror held (1, 777), (2, 10), (50, 20).
Both key styles passed.

**Successful commit.** The first success tests caught generated shadow
index names. Match definitions and rename constraints and standalone
indexes before committing. Refuse ambiguous matches. Checked planner
statistics before requesting the exclusive lock and after promotion,
and ran the same named upsert on both OIDs. A cache of five continued
at 6. Widened IDs reached 2,147,483,648 and 2,147,483,649 after the
retired table was dropped.

**Earlier refusal.** A second identity would restart independently.
Refusing it at cutover still left an installed mirror trying to update
a GENERATED ALWAYS column. Two tests failed. Preflight now refuses it
before creating the shadow, and app inserts keep working.

Default suite passed 179 tests in 17.55 seconds with two optional
autovacuum probes skipped. The existing guarded lock wait is provisional.
No swap timeout experiment ran.

### Swap Part 1 quiz — passed

1. The sequence issued 1 and someone inserted 50 manually. Which ID should follow a successful swap, and why?
2. Why not use `setval()` to move the serial sequence inside the swap transaction?
3. What breaks if the first rename commits and the second one fails?

Manual ID 50 makes 51 the safe next value when the sequence issued 1.
Compare the next sequence candidate with the highest stored key plus one.
An uncalled sequence can issue its current value. A failed transaction
would leave a `setval()` change behind. Committing the first rename alone
would leave the app without an `orders` table if promotion failed.

## Week 3, Step 2 — swap Part 2

**Connection errors.** The failing regression exposed a fake credential
in a driver exception and traceback locals. Filtering the displayed line
would still leave the driver's arguments visible. In `shadowswap/db.py`,
`connect_demo()` raises a fresh error outside the handler with the endpoint
and exception category. Six failure cases checked the exception chain and
formatted tracebacks with locals for both connection paths. Real sandbox
failures also passed the check without printing the reports.

**Late view.** In `tests/test_swap.py`, one session finished `verify()`.
Another committed a view named `order_ids` on `orders`. The old swap
succeeded, leaving the view attached to the retired table's OID. In
`shadowswap/swap.py`, `_check_cutover()` now calls `preflight()` on both
tables while both exclusive locks are held. Only the recorded mirror
triggers are allowed on the source. The shadow must have the widened type.
Compare owner OIDs and refuse a mismatch before moving the sequence.

**Evidence.** All 13 changes were tested with both serial and identity.
They covered views, incoming and outgoing foreign keys, grants, an extra
trigger, row security, column drift and different owners. Every refusal
kept the original OIDs and run. The next generated ID was 2 and its row
reached the mirror. On success a separate session saw both exclusive
locks in `pg_locks` during both preflight calls. The owner stayed the same.
The default suite passed 213 tests in 23.56 seconds and skipped the two
opt-in autovacuum probes.

### Swap Part 2 quiz — passed

1. A view is created on orders after verification. Which table would it read after an unchecked swap, and why?
2. Why not repeat preflight immediately before asking for the exclusive locks?
3. What breaks if the shadow belongs to a different role and we promote it anyway?

Views follow the original OID to `orders__old`. A dependency can appear
between the last check and lock acquisition. Changing owners can remove
the original role's ability to alter the table. Some privileges are
separate. PostgreSQL allows [TRUNCATE and grant options](https://www.postgresql.org/docs/16/sql-grant.html)
to be granted to other roles.

## Week 3, Step 2 — swap Part 3

**Recovering a lost reply.** The first test failed because `resume()`
rejected every swapped run. In `shadowswap/recovery.py`, `_confirm_swap()`
now reads the saved run again under the guard and both table locks.
The live OID must be the former shadow's and the retired OID must be
the original source's. Replacing either table under the same name stopped
recovery. A committed run cannot be aborted.

**Waiting writes.** The first destination test found no OID in the load
event. In `shadowswap/load.py`, writes now return `tableoid` alongside
ID and amount. Each write still commits with its receipt. In
`tests/test_swap_recovery.py`, three connections prepared the real
insert, update and delete automatically. Three more used fresh statements.
All six waited for a RowExclusiveLock on the source. The test observed
the migration PID blocking each writer before letting the swap proceed.

| Worker outcome | Original and mirror | Promoted only | Errors |
| --- | ---: | ---: | ---: |
| Killed before first rename | 6 | 0 | 0 |
| Killed between renames | 6 | 0 | 0 |
| Killed just before commit | 6 | 0 | 0 |
| Killed after visible commit, reply unread | 0 | 3 | 3 |
| Normal ID widening | 0 | 3 | 3 |
| Normal amount widening | 0 | 3 | 3 |

The worker used SIGKILL tests on disposable tables. For the lost reply,
the worker sent COMMIT without reading its result. Another session saw
the committed phase before the parent killed the worker. Every pre-commit
crash recovered in mirroring and a subsequent swap succeeded. Every
committed case kept the original table frozen. An earlier writer holding
the source lock committed its update and mirror before the swap proceeded.

The nine prepared writes failed with SQLSTATE 0A000, three of each action.
Their cached result type changed. None produced a receipt. A separate
repeatable-read transaction took its snapshot before backfill and then
tried to update ID 5 on the promoted table. It saw zero rows. The final
table still contained ID 5. Treat this separately from SQL errors.

In the recorded run, 136 confirmed writes including warmup matched 136
receipts. Checked OIDs and rebuilt all expected rows, including deletions.
See `runs/swap_part3_o3YPbgrY/errors.jsonl` and the per-case events,
lock observations and receipts in `evidence/` locally. All 11 Part 3 tests
passed in 3.52 seconds. The default suite passed 224 in 24.99 seconds,
with two optional autovacuum probes skipped.

### Swap Part 3 quiz — passed

1. A queued delete succeeds after commit. How can we tell which table handled it once the row is gone?
2. Why not swap back when the worker dies without reading the commit reply?
3. What breaks if we count a zero-row update from an old snapshot as a confirmed write?

`RETURNING tableoid` identifies the table that handled the delete even
when a trigger also removed the mirror row. A lost reply may hide a
committed swap. Reversing it can hide newer confirmed writes. A zero-row
update changed nothing and cannot justify a receipt.

## Week 3, Step 2 — swap Part 4

### Snapshots older than the copy

PostgreSQL's [MVCC caveats](https://www.postgresql.org/docs/16/mvcc-caveats.html)
explain why a table rewrite can appear empty to an older snapshot.
A transaction that already read the target would hold a conflicting
lock. In the control, the reader initially touched only the receipts.
After widening amount with plain ALTER, it saw zero orders and a new
session saw five. A rename has a related risk. A snapshot can see the
promoted table by name while missing some or all of the rows inserted
by later batches.

Both old-snapshot tests first failed because the swap went ahead.
In `shadowswap/swap.py`, the transaction that analyzes the completed
copy supplies an XID. After locking both tables, check other local
clients' [backend_xmin](https://www.postgresql.org/docs/16/monitoring-stats.html)
against that marker using XID ages. Refuse an equally old or older
horizon, disabled activity tracking or insufficient statistics access.
Release the locks on refusal. The app can finish on its own.

The repeatable-read and serializable readers still saw all five rows.
Trying to update ID 5 in each old snapshot raised 40001 through the
mirror. No receipt committed. In a fresh transaction the update changed
50 to 51, mirrored and survived promotion. A snapshot taken after
verification saw all five promoted rows. The horizon is conservative.
It cannot tell which tables a transaction will use. The test covers
ordinary clients on the local primary, not replica or background worker
snapshots. Concurrent monitoring is not a guarantee about every session.

### One prepared-statement retry

The first type-change test failed on a prepared read. The SQLSTATE
[0A000](https://www.postgresql.org/docs/16/errcodes-appendix.html) covers
many errors. In `load.request()`, require PostgreSQL's RevalidateCachedQuery
diagnostic and cached result type message. A different locale or changed
diagnostic fails closed. Only standalone, idle autocommit sessions qualify.
The first plan failed before executing the statement and the write
transaction rolled back. The connection must be open and idle again.

Retry a read with the same ID, an update or delete with the same ID and
receipt key, or an insert with the same amount and receipt key. Bypass
preparation only for that execution. Never automatically repeat a lost
commit, caller-owned transaction, unrelated error or zero-row result.
A trigger raising the same code and message did not qualify. A simulated
second failure stopped at two attempts and retained both errors.

The dashboard, CLI and trial report count the initial failure even after
a successful retry. The JSON event stores it in `retry_error`. Latency
covers both attempts. In `runs/swap_retry_kFuHPsAJ/`, all 36 queued
writes succeeded with nine first-attempt errors, three per write action.
All 144 writes including warmup matched receipts and physical destinations.
The earlier Part 3 run had 27 queued confirmations out of 36.

### Choosing the swap lock timeout

`tests/test_swap_timeout.py` ran real swaps with one queued update per
case. We observed the source lock chain with pg_locks and pg_blocking_pids.
The swap wanted AccessExclusiveLock. The app held RowExclusiveLock for
another 1.25 seconds after the queue formed. Ordinary autovacuum held
ShareUpdateExclusiveLock on a 120,000-row table with a deliberately slow
scan. Only the scratch table's cost settings changed. The writer requested
RowExclusiveLock. The server's deadlock timeout was 1 second.

| Blocker | Wait setting | Queued update | Both finished | Lock timeouts | Outcome |
| --- | ---: | ---: | ---: | ---: | --- |
| App | 150 ms | 156.95 ms | 1.98 s | 3 | Writer ran during backoff |
| App | 1,500 ms | 1,279.51 ms | 1.35 s | 0 | One snapshot refusal, fresh swap succeeded |
| Autovacuum | 150 ms | 150.86 ms | 4.33 s | 5 | Vacuum completed |
| Autovacuum | 1,500 ms | 1,072.40 ms | 1.20 s | 0 | Server interrupted vacuum |

Times to finish include preparation, retries and waiting for both jobs.
The long app trial first failed because the snapshot check refused a
newer writer. The repeat identified queued PID 42263, whose horizon
included the older app transaction. After the writer committed on the
original, the test rechecked the run and started a fresh swap. A snapshot
refusal does not trigger an automatic retry.

In the long vacuum trial, PostgreSQL logged cancellation of worker 42452
at block 235 of swap_test.orders. The server granted the swap lock in
1,003.94 ms. This was [regular autovacuum](https://www.postgresql.org/docs/16/routine-vacuuming.html#AUTOVACUUM).
Do not extrapolate to anti-wraparound maintenance. All four queued updates
committed 21 cents with matching receipts. Both app blockers committed 777.
No application session was cancelled. Raw results are in
`runs/swap_wait_eD5K4sow/`. These are single local observations.

Keep the existing smaller of 150 ms and half deadlock_timeout. Short
waits cost extra swap time but released the queue and let maintenance
finish. Each [lock_timeout](https://www.postgresql.org/docs/16/runtime-config-client.html#GUC-LOCK-TIMEOUT)
applies to one acquisition. Roll back before backoff and stop after ten
attempts. The cap does not bound total latency.

### Swap Part 4 quiz — passed

1. Why can a newer writer make the snapshot check refuse the swap?
2. Why not automatically retry every 0A000 or lost commit reply?
3. What breaks if we raise the wait to 1,500 ms to finish the swap sooner?

Question 1 follow-up. The queued writer had not acquired its table lock
when the swap identified its PID. A separate three-session check reproduced
the refusal without touching any app table. Transaction 98113 was still
open when the marker transaction 98114 committed. A newer read-only
transaction then took snapshot `98113:98115:98113`. Even after 98113
ended, the reader's `backend_xmin` remained 98113. The check refused
while the reader held that snapshot and passed when it ended. No trigger
ran. A row's `xmin` identifies the transaction that created that version.
The reader's snapshot kept its original lower bound because 98113 was
still in progress when the snapshot was taken. The reader's later start
time alone cannot establish what the snapshot can see.

## Week 3, Step 3 — one migration CLI

**Decision.** `shadowswap/__main__.py` runs the migration on one guarded
connection. Separate commands per stage would release the advisory lock
between processes. Each batch still commits independently. `migrate()`
loads the saved run again after backfill so `swap()` sees the committed
checkpoint. The final scan checks the actual data. A checkpoint alone
cannot prove equality. Status reads metadata on a separate connection.
The two recovery actions require an explicit run ID.

**Walkthrough.** The first subprocess test failed because the package
had no entry point. In a fresh five-row walkthrough the CLI estimated
49,152 extra bytes. Two-row batches advanced to keys 2, 4 and 5. Status
reported the same UUID and phase swapped. The next insert got bigint ID 6.

**Recovery.** The first interruption tests missed their stopping point
and exhausted lock retries. The tests now wait for PostgreSQL to report
the copier blocked behind the app's row lock on 3. Status saw key 2,
and a competing abort was refused. After killing only the CLI worker,
an app update to 777 mirrored. In separate runs, resume copied three
remaining rows and promoted the copy, while abort removed the shadow.
Both preserved 777. A completed swap could be confirmed and could not
be aborted.

**Failure handling.** A preexisting orders__old originally caused a late
failure with a mirror left running. Shadow creation now checks the name
up front. In another run an old snapshot blocked cutover. With the last
key already at 5, resume caught a corrupted amount on 2. A new mirrored
app update repaired that row and the next resume succeeded.

Six CLI tests passed in 6.50 seconds. The default suite passed 239 tests
in 36.17 seconds and skipped four optional vacuum tests.

### Unified CLI quiz — passed

1. The CLI dies after key 2 commits. How does resume pick up at row 3 and preserve an app update to row 2?
2. Why not hold one database transaction open for the entire migration?
3. What breaks if resume treats last_key = 5 as proof that all five rows match?

Key 2 committed with the copied rows. PostgreSQL kept mirroring updates
while the CLI was down. The next batch starts above 2. One transaction
would retain locks and lose all progress on rollback. A checkpoint says
where scanning stopped. A fresh comparison catches missing or stale rows.

## Week 3, Step 4 — backfill throttling

### Rehearsing recovery

The [zsh walkthrough](TRY_CLI.md) creates two 200,000-row tables in
one disposable schema. We killed only the Python workers. The first
stopped at key 103,700. An update to 777 reached the mirror while the
CLI was down. Resume preserved it and widened amount to bigint. Abort
on the second table at key 103,900 left all 200,000 rows with integer
amounts. We dropped the lab afterward.

### Choosing a signal

The copier can time a batch and count its lock retries even when the app
runs elsewhere. It cannot normally see request latencies. In
`shadowswap/backfill.py`, `backfill()` measures the time through commit
using a monotonic clock. Only the opt-in `--throttle` path asks
`throttle_pause_ms()` how long to sleep before the next batch.

Earlier 5,000-row trials averaged roughly 27 ms per batch. We chose
20 ms as a starting budget to exercise the controller on this machine.
Sleep for the excess over 20 ms, capped at 100 ms. A lock timeout or
deadlock retry requests the full 100 ms. Existing rollback and lock
retry delays still apply. A quick batch restores full speed immediately.
The first test failed because no batch timer existed. With a simulated
50 ms batch it now observes a 30 ms pause, an idle migration transaction,
the committed checkpoint and a real update that reaches the mirror.
The session guard stays held. The copier never reads the app log.

### Three paired measurements

PostgreSQL 16.15 in Docker. Each trial copied the 10M seed to a fresh
schema and widened amount on its shadow. Four workers scheduled 100
requests/s, with ten seconds on each side of the copy. The same workload
mix used independently sampled IDs. Settings ran off/on, on/off, off/on.
The measured phase was backfill, with no swap. For requests scheduled
during copying, nearest-rank p99 includes waiting for a worker and any
completion after the window. The full trial time also covers process
startup, seed copy, setup, warmup, cooldown, verification and cleanup.

| Pair | Throttle | App p99 (ms) | Copy (s) | Full trial (s) | Requested sleep (s) |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | Off | 193.32 | 61.139 | 106.684 | 0 |
| 1 | On | 103.62 | 79.965 | 118.298 | 18.112 |
| 2 | On | 75.50 | 77.657 | 120.141 | 17.095 |
| 2 | Off | 126.46 | 56.132 | 93.614 | 0 |
| 3 | Off | 117.55 | 56.341 | 95.449 | 0 |
| 3 | On | 83.57 | 73.836 | 111.766 | 15.366 |

Median p99 went from 126.46 to 83.57 ms, down 33.9%. Median backfill
time rose from 56.34 to 77.66 s, up 37.8%. Full-trial medians were
95.45 and 118.30 s. Across all three runs per setting, wall time totaled
295.75 s off and 350.21 s on. Each throttled run requested 2,000 pauses
and no lock retries. The observed slowing came from batch duration alone.

The first attempt at pair 3 stopped during cleanup after the unthrottled
copy passed verification. Its p99 was 75.29 ms and copy time was 54.61 s.
The shadow lock timed out during abort. The blocker was not identified.
We rechecked the 5,594 receipts, both sets of 10M rows and seed, then
removed that disposable schema. A complete trial time was unavailable.
We repeated both settings after the session break. Retained evidence
for the excluded attempt is in `runs/backfill_15486729e18e/`.

Recomputed the six p99s from raw finish minus scheduled timestamps and
checked 39,373 receipts across 52,511 requests. Of these requests,
40,505 were scheduled during the measured windows. No errors, missing
rows, extra rows or differing values. See the local
`runs/throttle_0e65f3a9ea39/comparison.csv` for trial IDs and totals.
This small sample on one host does not establish an optimal budget.
Slow batches can also reflect resource pressure unrelated to app traffic.

The default suite passed 247 tests in 35.23 seconds. Four optional vacuum
probes skipped. The original 10M seed passed its final check and all
disposable schemas from these trials and the lab were gone.

### Why cleanup failed on the excluded copy

The final response was at 06:53:16.390 UTC on December 28, 2026.
All 7,462 requests succeeded. Rebuilding the 5,594 writes from the
traffic log matched both receipt files exactly, including operation,
action, ID and amount. The saved comparison found zero mismatches.

The PostgreSQL log shows PID 49011 timed out ten times between
06:53:20.549 and 06:53:29.522 UTC on this statement alone.

```sql
LOCK TABLE ONLY "backfill_15486729e18e"."orders__shadow" IN ACCESS EXCLUSIVE MODE
```

`backfill_trial.main()` calls `recovery.abort()` after verification.
`guarded_change()` locks the source first. The second lock in
`_recover()` timed out before removing the mirror or dropping the shadow.
With a 1 s deadlock timeout each attempt gets 150 ms. `retry_lock()`
rolls back between attempts, with nine pauses totaling 7.4 s. The
zero retries in results.json count only copy batches.

The retained server log (`runs/backfill_15486729e18e/cleanup.log`) names
the waiter only. There was no blocker sample. Current `log_lock_waits`
is off. We cannot identify the original blocker from these records.

Separate reproduction in `runs/probe_cleanup_e5ef35187a6b/waits.json`:
a reader selected three shadow rows and left its transaction open.
Sampling `pg_locks` and `pg_blocking_pids()` captured PID 77677 holding
AccessShareLock for all ten waits by PID 77679, which also held
AccessExclusiveLock on the source during each wait. Abort returned
55P03 after 9.091 s. The run remained in mirroring, an update to amount
111 reached both tables, and abort succeeded after reader commit. The
live update survived. Removed the disposable schema.

### Throttling quiz — passed

The 20 ms budget applies afresh to each batch. With more work left
and no retries, the pauses are 30 ms and zero. A fast batch tells us
only that this batch finished under budget.

1. A batch commits in 50 ms without retries. How much time does the copier request for its pause, and what happens if the next batch takes 12 ms?
2. Why not use the app's p99 as the throttle input, and what can batch duration tell us instead?
3. What breaks if we sleep before committing the batch and releasing its row locks?

### Full migration benchmark — pilot runs

Two incomplete sessions are separate from the six measured trials.
We kept the raw logs, checked confirmed writes and removed only the
verified scratch schemas. PostgreSQL timestamps below are UTC on
December 28, 2026.

- `e2e_0bf1b73dfd3a_1_alter` exhausted ten 150 ms lock waits on ALTER
  between 11:07:03.324 and 11:07:12.144. The column was still integer.
  All 1,899 requests succeeded and 1,423 writes matched receipts.
  The table's last autovacuum finished at 11:07:13.600. We added the
  same VACUUM ANALYZE to every fresh copy before starting traffic.
- `e2e_91bf7ec2c3ed` completed one ALTER. Its first throttled CLI run
  reached key 10M, then PID 78728 failed ten times to get SHARE UPDATE
  EXCLUSIVE on orders__shadow between 11:10:09.235 and 11:10:18.105.
  That is the lock before ANALYZE in swap(), before verification and
  cutover. The shadow's last autovacuum and autoanalyze finished at
  11:10:17.360 and 11:10:18.660. The run remained in mirroring. All
  9,504 requests succeeded. Rechecked 7,128 writes and the 10M rows
  on each side with zero differences before aborting.
- The maintenance timestamps are evidence of timing only. Neither
  pilot sampled the blocking PID during the operation. In the final
  design both methods sample waiting DDL locks every 50 ms during
  traffic and cleanup. A short wait can fall between samples.

### Three alternating pairs on 10M rows

One PostgreSQL 16.15 session in `runs/e2e_665afd5d8666/`. Each trial
used a fresh identity sequence and 10M-row copy, VACUUM ANALYZE,
four psycopg workers and 100 arrivals/s. The same mix of reads,
updates, inserts and deletes ran for ten seconds before and after
widening orders.amount from integer to bigint. Automatic statement
preparation stayed on. ALTER went first in each pair.

| Method | Gap ms | p99 ms | 0A000 | Failed | Mismatches | Verified writes | Operation s | Trial s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ALTER 1 | 7278.56 | 7203.66 | 4 | 0 | 0 | 2049 | 7.32 | 41.32 |
| Swap 1 | 212.44 | 55.32 | 6 | 0 | 0 | 7488 | 79.86 | 113.99 |
| ALTER 2 | 7841.87 | 7768.40 | 4 | 0 | 0 | 2090 | 7.89 | 42.24 |
| Swap 2 | 205.82 | 51.15 | 5 | 0 | 0 | 8208 | 89.45 | 123.72 |
| ALTER 3 | 7468.91 | 7390.65 | 4 | 0 | 0 | 2064 | 7.52 | 42.20 |
| Swap 3 | 194.62 | 42.52 | 4 | 0 | 0 | 7301 | 77.36 | 151.39* |

In `end_to_end.summarize_trial()`, the gap spans consecutive responses
anywhere in the workload. The nearest-rank p99 uses finish minus
scheduled time for arrivals during the operation. A request that waits
in a worker queue until after commit still counts. For example, Swap 3
had a 194.62 ms response gap but the slowest individual request took
305.80 ms. Other workers can still respond while one request waits.

The operation timer covers ALTER through commit or the full throttled
CLI process through swap and exit. All six completed in one invocation
each. Trial time also covers copy setup, warmup, cooldown, draining,
verification and removal. *Swap 3 reached verification in about 110.76 s.
The automatic cleanup timed out. Its 151.39 s wall time runs from
directory creation through manual recovery including investigation,
using filesystem birth time and the clock after successful removal.
The original per-trial results and recovery.json are both retained.

Independent checks recomputed the metrics and checked the schedule and
receipts for 38,947 requests and 29,200 writes. Each worker's write OIDs
switched once on swap. All 27 cached-plan errors recovered on one
retry. Each CLI verified its mirror at one snapshot. After traffic,
`baseline.verify()` matched confirmed writes to receipts, checked every
seeded amount plus its increments, and reconciled inserts and deletes.
All scratch schemas were removed. The seed remained 10M correct rows
with integer columns and the original sequence position.

Two distinct waits are directly attributable to autovacuum. See
`ddl-waits.log` and the trial `locks.jsonl` files. Times are UTC.

- Swap 2 had nine 55P03 errors before ANALYZE. Samples from 11:16:30.207
  to 11:16:38.032 show PID 80110 waiting on PID 80359 holding
  ShareUpdateExclusiveLock on orders__shadow. The tenth attempt worked.
- Swap 3 had ten 55P03 errors during cleanup after verification. PID
  79285 needed AccessExclusiveLock on the promoted orders for DROP.
  Samples from 11:19:26.541 to 11:19:35.544 identify PID 81019 holding
  ShareUpdateExclusiveLock. Autovacuum finished at 11:19:37.105.
  Rechecked phase swapped, live OID 111283, retired OID 111269, bigint,
  contents and all 7,301 receipts before retrying cleanup. We then added
  one extra bounded round of cleanup retries after rollback and saved
  elapsed time through verification. The six timings predate that change.
  In `runs/probe_cleanup_f17599446b44`, a 9.7 s reader forced ten timeouts.
  The next attempt removed the scratch schema after the reader committed.
  The suite passed 251 tests in 35.65 seconds with four optional skips.

### Full migration quiz — passed

1. Why not compute p99 using only responses that finished during ALTER?
2. How could Swap 3 have a 195 ms response gap and a 306 ms slowest request?
3. What breaks if we treat a cleanup timeout as proof the swap rolled back and rename the old table back?

## Week 4, Step 1 — widening the identity primary key

### The pilot caught a sequence limit

The first test created a fresh identity table and passed. The real
benchmark uses `baseline.copy_orders()`, which creates a disposable
table with `LIKE ... INCLUDING ALL`. On that path, the pilot in
`runs/e2e_id_562a0fe62627/` failed the post-traffic sequence check.

After plain `ALTER COLUMN id TYPE bigint`, both the column and the
owned sequence were bigint. Yet `pg_sequence.seqmax` was 2,147,483,647.
On that scratch copy a probe restarted the sequence at the limit,
inserted ID 2,147,483,647 and saw SQLSTATE 2200H on the next insert.
The probe rolled back and the original sequence position was restored.
All 2,041 traffic writes still matched receipts before cleanup. This
failed pilot is excluded from the six measured runs.

A small comparison on the same server isolated the difference. A new
identity column reached the bigint maximum. The LIKE copy retained the
integer maximum, with or without restarting at 4 before widening.
The regression test now uses the same copy path as the benchmark.
Deleting the last issued ID also tests for accidental reuse.

The timed baseline in `baseline.rewrite()` now does both changes in
one statement on the disposable identity table.

```sql
ALTER TABLE orders
    ALTER COLUMN id TYPE bigint,
    ALTER COLUMN id SET NO MAXVALUE;
```

`swap._handoff_id()` already widens the owned sequence and sets
NO MAXVALUE. `end_to_end.verify_identity()` checks ownership and
the bigint maximum, then asks for a generated ID above every confirmed
insert, including deleted ones. It restarts only the drained scratch
sequence and inserts through 2,147,483,649. The probe rows and RESTART
roll back. A normal sequence allocation can still advance the counter.
These probes run after the timed operation, outside traffic and receipts.

### Six measured runs

On PostgreSQL 16.15, `python3.13 -m shadowswap.end_to_end --column id`
alternated ALTER and throttled CLI runs in `runs/e2e_id_32d5b914a8fa/`.
Every copy started with 10M rows. Four workers shared 100 scheduled
requests/s with automatic preparation on and 10 s of traffic before
and after. Gap is the longest time between responses. Nearest-rank
p99 includes queue time for arrivals during the operation. The operation
covers the baseline statement through commit or the entire CLI invocation.
Trial time also covers setup, surrounding traffic, checks and cleanup.

| Run | Gap ms | p99 ms | 0A000 | Failed | Mismatches | Writes | Operation s | Trial s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ALTER 1 | 7370.63 | 7295.46 | 4 | 0 | 0 | 2055 | 7.42 | 43.53 |
| Swap 1 | 227.81 | 56.79 | 4 | 0 | 0 | 7597 | 81.33 | 115.06 |
| ALTER 2 | 7586.31 | 7511.96 | 4 | 0 | 0 | 2072 | 7.63 | 44.68 |
| Swap 2 | 586.86 | 637.83 | 4 | 0 | 0 | 7517 | 80.24 | 116.13 |
| ALTER 3 | 7416.33 | 7341.65 | 4 | 0 | 0 | 2059 | 7.46 | 44.19 |
| Swap 3 | 159.94 | 45.64 | 6 | 0 | 0 | 7258 | 76.77 | 110.36 |

The median response gap fell 96.9% and median p99 fell 99.2%. The
median CLI operation took 10.8 times as long. These are three pairs
on one local instance. App traffic ran longer on the slower path.

The audit recomputed all six timing summaries, matched 28,558 writes
against receipts across 38,090 requests and checked each worker switched
OID once per swap. The highest confirmed ID from the original table
and the lowest on the promoted one were 10,002,280 → 10,002,281,
10,002,252 → 10,002,253 and 10,002,168 → 10,002,169. Each copy's
natural next ID was one above its highest traffic insert. All six then
generated 2,147,483,647, 2,147,483,648 and 2,147,483,649.

All 26 cached-plan errors recovered on the single permitted retry.
Separately, lock samples and server logs identify autovacuum PID 85167
blocking Swap 1's pre-ANALYZE lock once, and PID 85821 blocking Swap 2's
cleanup for three attempts. Both recovered within the ordinary retry
budget. No CLI resume was needed.

Swap 2's 107 requests over 500 ms were scheduled in seconds 30 and 31.
The slowest spent 650 ms waiting for a worker and 430 ms in service.
The first confirmed write on the promoted OID finished at 90.198 s.
A checkpoint began shortly before the spike. Timing alone cannot
establish the cause. All trials and the excluded pilot were cleaned up.
The original seed passed again. Suite result was 252 passed, four
optional skips in 35.58 s.

### Week 4 Step 1 quiz — passed

Check sequence ownership, position and MAXVALUE independently. Even
a bigint sequence can stop at 2,147,483,647. The spike occurred long
before the first confirmed write on the promoted table.

1. Why not accept the migration after checking only that the ID column and sequence both say bigint?
2. What breaks if the original sequence issued ID 500, that row was deleted, and the promoted sequence restarts at MAX(id) + 1 when MAX(id) is 499?
3. How can we tell whether Swap 2's 638 ms p99 spike came from the final rename, and what remains unknown?

## Week 4, Step 2 — one-command crash demo

`./demo` creates a private Python environment, then `demo.database()`
starts a randomly named Compose project with a temporary password and a
loopback port assigned by Docker. This keeps the regular database, seed
and credentials separate even when another checkout is already running.
The demo uses 50,000 rows, four workers and small 20-row batches for
visibility. This workload has no fixed arrival rate. Use the benchmark
runner for performance comparisons.

`Demo` pins the graph to this run's traffic file. The controller sends
a kill signal only to the CLI child after a committed batch. The app and
PostgreSQL keep running. `demo.migrate()` reads the saved key and UUID
from PostgreSQL, then invokes the real resume command. A printed progress
line can lag the last committed key. Killing the demo controller itself
is outside this exercise. Ctrl+C ends the demo and tears down its database.

On a clean checkout with the pending demo files applied, the command
created its venv without a password file or preexisting logs. Using
the graph buttons, the copier stopped at key 35,900. Another 2,437
writes committed before resume. The same UUID reached swapped.
`baseline.verify()` checked receipts and final contents and
`verify_identity()` crossed the old integer ceiling. All 8,473 writes
matched. Four cached-plan errors recovered. A second uninterrupted run
verified 5,317 writes with five recovered errors. Both runs had zero
mismatches.

The automated 2,000-row regression in `runs/demo_df0ee74a6753/`
stopped at 1,000, counted 869 writes while stopped and verified 2,492
writes. Four errors recovered. Confirmed all four test projects were
removed and the original 10M seed still passed. The suite passed 255
tests with four optional skips in 51.04 s.

### Week 4 Step 2 quiz — passed

1. Why not use the last checkpoint displayed in the browser as the resume cursor?
2. What breaks if the kill button stops the entire Compose project instead of only the migration child?
3. The graph showed 2,437 more writes while the copier was down. How did those changes reach the shadow, and how did we check them after cutover?

## Week 4, Step 3 — packaging and GitHub Actions

The first fresh environment couldn't import ShadowSwap. pip refused
the directory because it lacked package metadata. From the checkout,
run `python -m pip install .` in a fresh Python 3.12+ virtual environment.
Use `python -m pip install '.[test]'` to include pytest.

`pyproject.toml` connects the installed `shadowswap` command to
`shadowswap.__main__.main()`. An editable install can hide missing
dashboard files by loading them from the checkout. The wheel includes
all four assets. Run `python -I /path/to/tests/check_install.py` outside
the checkout to check their location and the four commands.

Run database commands from the directory containing `compose.yaml`
and `.postgres-password`. The installed CLI uses `db.project_dir()`
for both the credential lookup and the Docker volume space check.
In a fresh Python 3.13.9 environment, pip check and the install check
passed before installing any test tools. On a disposable database,
`shadowswap run public orders id --batch-size 2` copied through keys
2, 4 and 5. Status showed swapped, all five rows matched and the next
insert returned bigint ID 6. Docker removed the project and its volume.

[Actions run 52314316717](https://github.com/Avaneeshchavan/shadowswap/actions/runs/52314316717)
tested 23600a9 on Ubuntu with PostgreSQL 16. Each job installed the
package in a new venv and ran from a temporary directory with its own
Compose file and generated password. Both jobs passed 255 tests and
skipped four opt-in vacuum probes. Pytest took 38.03 s on Python 3.12
and 45.38 s on 3.13.

### Week 4 Step 3 quiz — passed

ID 6 checks the next generated value for the role used. It doesn't
establish other roles' privileges or prove all old objects were removed.

The first [main run](https://github.com/Avaneeshchavan/shadowswap/actions/runs/52315352413)
passed on 3.13. On 3.12 the crash test saw the advisory guard still
held after SIGKILL. Waiting for the Python process only proves the
client exited. The test now waits up to five seconds for that specific
backend PID to leave pg_stat_activity before checking recovery.

1. Why not test the package only with an editable install inside the checkout?
2. What breaks if the installed CLI looks for the password and Compose file under `site-packages`?
3. What did the five-row migration and the next insert prove beyond a successful `shadowswap --help`?

The recovery test fix passed [main CI](https://github.com/Avaneeshchavan/shadowswap/actions/runs/52315849612)
at 789a3f6. Python 3.12 took 37.33 s and 3.13 took 50.43 s for pytest,
each with 255 passed and four optional skips.

## Week 4, before Step 4 — choosing the migration database

The original installed command ignored a custom target and tried the
demo password file. The first regression test reproduced this.
`db.connect_target()` now uses `SHADOWSWAP_DSN` for status and for the
guarded session shared by run, resume and abort. Unset selects the demo.
Blank or invalid values fail. A connection failure discards the driver's
exception before raising a generic error, keeping connection details
out of errors and traceback locals.

The demo and benchmark strip the override when launching their CLI
workers. For custom targets, `shadow.create_shadow()` estimates bytes
from the selected database and requires confirmation because the demo
volume cannot establish free space on another server.

The reinstalled command ran outside the checkout against shop_test on
a second local PostgreSQL 16.15 server. A wrong password produced a
generic failure. Declining the space check left no shadow. After
confirmation, all five rows matched and the next ID was bigint 6.
Status and resume confirmed the committed swap. Abort refused it.
The separate shadowswap database on that server had no orders table.
The local suite passed 259 tests with four optional skips in 51.67 s.

### Database selection quiz — passed

The copier drops the custom override and inherits the demo's own port
and password file. The estimate doubles the current relation size,
including indexes. Actual WAL and temporary space can vary.

1. Why not fall back to the demo database when a supplied connection string fails?
2. What breaks if the demo seeds its own database but the copier inherits your custom target?
3. Why does the CLI still need disk-space confirmation after it measures the target table?

## Week 4, Step 4 — presenting the evidence

The [README](../README.md#benchmarks) puts the cost of the longer
migration next to the shorter gap between responses. The first docs
check failed because the old README lacked the paired results. Recomputed
each median and maximum from the three trials per method in
`e2e_id_32d5b914a8fa` and `e2e_665afd5d8666`. All four rows matched.
The measurements come from the original trials.

For ID widening, ShadowSwap run 2 had the worst response gap (586.86 ms)
and p99 (637.83 ms). Run 1 took longest (81.33 s). Combining those
maxima into one supposed trial would invent an observation. The
1,080.15 ms slowest request in run 2 included time waiting for a worker.
The other workers could still respond during that wait.

For amount widening, run 2 spent 89.45 s in the CLI. Run 3 took
151.39 s overall including manual recovery of benchmark cleanup.
The swap had already committed. Reversing it could lose subsequent writes.
These trials tested one local PostgreSQL setup with an administrator role.

### Week 4 Step 4 quiz — passed

1. Why not describe the identity migration as 32 times faster based on the drop from 7.42 s to 228 ms?
2. In ID run 2, how could one request take 1,080.15 ms while the longest gap between responses was only 586.86 ms?
3. What breaks if an operator treats the cleanup timeout in amount run 3 as a failed swap and renames the old table back into place?

The 227.81 ms figure is the median of three longest response gaps.
It measures what the four clients observed. It does not isolate lock
time. In ID run 2, the slowest request was scheduled at 30.64 s and
spent 649.82 ms waiting for a worker and 430.33 ms in service. It
finished well before the first confirmed write on the new table at
90.198 s. A queue draining after the swap cannot explain that request.
