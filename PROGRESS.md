# ShadowSwap progress

## Week 4 handoff

**Step 4, README and MIT license — passed.** The quiz covered response
gaps versus migration time, individual request latency under concurrency,
and why a cleanup timeout cannot reverse a committed swap.

- README covers the crash demo, Mermaid diagram, connection selection,
  CLI recovery, both 10M comparisons, production caveat and limitations.
  The demo video section awaits a recording. Detailed instructions and
  the earlier baseline moved to `docs/LOCAL.md`.
- Checked the medians and maxima against the 12 existing trial records,
  plus internal links, headings and code fences. No benchmark rerun.
  The diagram has not been previewed on GitHub.
- The mock interview is deferred at the student's request. Proceed
  with resume bullets using the saved measurements.

**Before Step 4, database selection — passed.** The quiz covered wrong
targets, keeping demo workers isolated and checking free space separately.

- Step 3 pushed as 4c844b1. The recovery test fix in 789a3f6 passed on
  [main](https://github.com/Avaneeshchavan/shadowswap/actions/runs/52315849612).
  Removed the temporary CI branch and confirmed the remote refs.
- The migration CLI reads `SHADOWSWAP_DSN`. Unset selects Compose.
  Invalid or blank settings fail without fallback. Custom targets use
  the existing unknown-space confirmation. Demo and benchmark workers
  stay on their own database.
- Reinstalled the wheel outside the checkout. Tested all four commands
  with a separate PostgreSQL 16.15 container and database shop_test.
  Five matching rows, next bigint ID 6. Wrong password and declined
  space confirmation failed safely. Removed both disposable projects.
- Local suite with these changes passed 259 tests, four optional skips
  in 51.67 s. One pytest warning about anyio imported before assertion
  rewriting. Pushed as f9ce237. Both Python versions passed 259 tests
  and skipped four on [main](https://github.com/Avaneeshchavan/shadowswap/actions/runs/52316904009).

**Step 3, packaging and GitHub Actions — passed.** The quiz covered
install isolation, project files and the limits of checking CLI help.
A separate CI snapshot at 23600a9 on
`ci/step-3-packaging` passed [GitHub Actions](https://github.com/Avaneeshchavan/shadowswap/actions/runs/52314316717).

- Fresh Python 3.13.9 venv, regular pip install, pip check and
  `tests/check_install.py` passed outside the checkout. A disposable
  five-row migration preserved every row and generated bigint ID 6.
- PostgreSQL 16 on GitHub Actions, 255 passed and four opt-in vacuum
  tests skipped per job. Python 3.12 took 38.03 s and 3.13 took 45.38 s
  for pytest. No new open bugs.

**Step 2, one-command demo — passed and pushed as d68020f.** The quiz
covered committed checkpoints, killing just the copier, and checking
triggered writes with receipts and final contents.

- `./demo` starts isolated PostgreSQL 16, a live graph, four workers
  and a real ID migration. Default 50,000 rows. Kill the copier once
  in the browser and resume the saved run. `./demo --kill` automates it.
  Ctrl+C exits the demo and removes the disposable database.
- Fresh clone plus pending Step 2 changes, no seed or password file.
  Manual browser kill at key 35,900, 2,437 writes during downtime,
  8,473 verified. Uninterrupted run verified 5,317 writes. Zero
  mismatches. All demo projects removed. Original 10M seed unchanged.
  The automated test also passed (869 writes while stopped).
  Suite result was 255 passed, four optional skips in 51.04 s.

**Step 1, 10M identity benchmark — passed.** The quiz covered sequence
wiring and limits, avoiding reuse of deleted IDs, and distinguishing
timing evidence from causation. Week 3 was committed as 904fbb8.

- `python3.13 -m shadowswap.end_to_end --column id` ran three alternating
  pairs on fresh 10M copies. ID is now the default. Use `--column amount`
  for the older benchmark. Evidence in `runs/e2e_id_32d5b914a8fa/`.
- A pilot exposed an integer sequence ceiling on LIKE copies after a
  type-only ALTER. The measured baseline includes SET NO MAXVALUE in
  the same statement. All six generated IDs through 2,147,483,649.
- Median response gap 7416.33 vs 227.81 ms, p99 7341.65 vs 56.79 ms,
  operation time 7.46 vs 80.24 s (ALTER vs ShadowSwap). Swap 2's p99
  rose to 637.83 ms during the run. The cause remains unproven.
- Checked 38,090 requests, 28,558 writes and all three ID handoffs.
  All 26 cached-plan errors recovered. No failed requests or mismatches.
  One ANALYZE wait and three cleanup waits timed out and recovered.
  The seed passed and all trial schemas were removed. 252 passed,
  four optional tests skipped in 35.58 s.

## Week 3 handoff

**Week 3, full migration benchmark (Step 3 of the CLI series) — passed.**
The student explained scheduling bias, the aggregate response gap versus
individual latency, and why a cleanup timeout cannot undo a committed swap.

- `python3.13 -m shadowswap.end_to_end` alternated three plain ALTER
  and three throttled CLI runs on six fresh 10M copies. Same amount
  widening, four workers and 100 requests/s. See the measured session
  in `runs/e2e_665afd5d8666/results.json`. Two incomplete pilot sessions
  are documented separately.
- Median response gap 7468.91 vs 205.82 ms, p99 7390.65 vs 51.15 ms,
  operation 7.52 vs 79.86 s (ALTER vs ShadowSwap). All 27 cached-plan
  errors recovered. No failed requests or mismatches. Independently
  checked all 38,947 requests and 29,200 write receipts.
- Autovacuum blocked ANALYZE on swap 2 and cleanup on swap 3. The last
  trial required manual cleanup after verifying the committed state again.
  No scratch schemas remain. The seed passed its final check. The runner
  now saves time through verification and allows one more bounded round
  of cleanup retries. A 9.7 s reader probe proved it recovered after ten
  timeouts. 251 tests passed in 35.65 s, four opt-in vacuum tests skipped.

**Week 3, Step 4, throttling (Step 2 of the CLI series) — passed and pushed at 423ebee.**
The student explained the independent pauses, database signals and
why to release locks before sleeping.

- `--throttle` on run, resume and backfill_trial uses batch duration
  and retry counts. It sleeps between transactions for time over 20 ms
  up to 100 ms, or 100 ms after a retried batch. Default off. The
  copier never consumes app latency. The [walkthrough](docs/TRY_CLI.md)
  passed both the kill/resume and kill/abort paths on disposable tables.
- Three completed 10M pairs at 100 requests/s with four workers gave
  median app p99 of 126.46 ms off and 83.57 ms on. Median copy time
  was 56.34 vs 77.66 s. Median total trial time was 95.45 vs 118.30 s.
  These are backfill trials only. All 39,373 confirmed writes matched
  receipts. No errors or mismatches in the six completed runs.
- PostgreSQL recorded ten cleanup timeouts on `orders__shadow` in
  `backfill_15486729e18e`. The historical blocker was not logged.
  All 5,594 receipts matched again. A three-row reproduction captured
  all ten waits and verified recovery. See `docs/INTERVIEW.md`.
  The excluded copy was removed and both settings repeated for pair 3.
  See `runs/throttle_0e65f3a9ea39/comparison.csv`.
- 247 tests passed in 35.23 s. Four opt-in vacuum tests skipped. All
  trial and lab schemas were gone. The original benchmark still had
  10M rows, correct values, integer types and its original sequence value.

**Week 3, Step 3, unified migration CLI — passed and pushed to main at 24f9bf4.**
The quiz covered
atomic checkpoints, independent mirror triggers and why resume verifies
the rows again before cutover.

- `python3.13 -m shadowswap run SCHEMA TABLE COLUMN [--batch-size N]`
  runs through cutover. The four swap lessons passed, so the entry point
  now accepts named local schemas. Only disposable tables were tested.
  The CLI reports a UUID and committed checkpoints. An occupied retired
  name stops setup before shadow creation.
- `status SCHEMA TABLE [RUN_ID]` can read progress while copying.
  `resume SCHEMA TABLE RUN_ID` continues through verification and swap or
  confirms an already committed swap. `abort SCHEMA TABLE RUN_ID` refuses
  committed swaps. Stop the original worker before either recovery command.
- A separate CLI walkthrough widened five IDs with checkpoints 2, 4 and
  5. A new insert got bigint ID 6. Two interrupted runs preserved an
  update to 777 through resume and abort respectively. A damaged shadow
  stopped resume despite a complete checkpoint.
- All six CLI tests passed in 6.50 s. The default suite passed 239 tests
  in 36.17 s with four opt-in autovacuum probes skipped. Confirmed the
  CLI and swap scratch schemas were gone.

**Week 3, Step 2, swap Part 4 — passed and pushed to main at 8d7f6c9.**
The follow-up explained why
the newer reader's snapshot kept the older transaction's XID as its
lower bound. All four swap lessons have passed.

- `swap._check_snapshots()` refused old repeatable-read and serializable
  snapshots under both locks. The existing rows stayed visible. An old
  transaction could still get 40001 from the mirror. A fresh update and
  a later swap passed. The xmin test can refuse newer sessions too.
- `load.request()` retries the specific cached result type error once for
  standalone reads and writes. Across six crash and swap cases, 36 queued
  writes and 108 warmup writes matched receipts and table OIDs. Nine
  recovered errors stayed in the logs in `runs/swap_retry_kFuHPsAJ/`.
- Keep the smaller of 150 ms and half deadlock_timeout per lock.
  The short candidate let ordinary autovacuum finish and queued updates
  took 151–157 ms. At 1,500 ms, PostgreSQL cancelled scratch autovacuum
  and queued updates took 1,072–1,280 ms. One observation per case in
  `runs/swap_wait_eD5K4sow/`. No application session was cancelled.
- All four lock experiments passed in 69.37 s. The default suite passed
  233 tests in 31.11 s, skipping four opt-in vacuum cases. Confirmed
  `swap_test` gone. The two older trigger vacuum probes were not rerun.

**Week 3, Step 2, swap Part 3 — passed and pushed to main at f1e6404.**
The quiz covered write OIDs,
unknown commit outcomes and zero-row updates. Use disposable tables only.

- `tests/test_swap_recovery.py` observed six waiting writers per case.
  All 18 writes queued during three pre-commit kills landed on the original
  and mirrored. A lost commit reply and two normal swaps yielded nine
  writes on the promoted table and nine prepared-query errors (0A000).
  All 136 logged confirmations including warmup and an earlier writer
  matched receipts, table OIDs and reconstructed contents. Evidence is in
  `runs/swap_part3_o3YPbgrY/`. No generated evidence belongs in Git.
- A transaction with a pre-backfill repeatable-read snapshot missed
  order 5 after promotion. Its update returned no row and no receipt.
  Old snapshots and prepared result type changes remain client limitations.
- `resume()` recognizes a committed run by ID and verifies the promoted
  and retired OIDs under locks. It requires the retired table to remain.
  It never renames either table. Abort refuses a committed run.
- The default suite passed 224 tests in 24.99 seconds and skipped the
  two opt-in autovacuum probes. Confirmed `swap_test` gone.

**Week 3, Step 2, swap Part 2 — passed and pushed to main at d04b1ef.**
The quiz covered view OIDs,
the race before locking and the risks of changing owners. Keep all swaps
on fresh disposable tables.

- `connect_demo()` reports the endpoint and error category without the
  driver's message or traceback. Tested both connection paths with fake
  credentials and checked actual sandbox failures without printing them.
  Rotated the local password separately. PostgreSQL rejected the old
  credential. Both fresh connection paths and all seven connection tests passed.
- After verification, `_check_cutover()` rechecks both locked tables,
  including dependencies, columns, keys, mirror and matching owners.
  It refuses ownership differences. The initial late-view test reproduced
  an unsafe promotion. All 26 late-change cases now refuse and the next
  insert still mirrors. Two success tests observed both exclusive locks
  during both checks and confirmed that the live owner stayed the same.
- The default suite passed 213 tests in 23.56 seconds. Two optional
  autovacuum tests skipped. Confirmed `swap_test` was gone.

**Week 3, Step 2, swap Part 1 — passed and pushed to main at c1873c8.**
The quiz covered manual IDs,
transactional sequence restart and atomic renames.
Use only fresh disposable tables in `swap_test` until all four parts pass.

- `shadowswap/swap.py` analyzes and verifies, then hands off IDs,
  restores names, retires the source, promotes the shadow and records
  `swapped` in one cutover transaction. No CLI. Use fresh state tables.
  Older phase checks do not allow `swapped`.
- Both serial and identity passed the forced failure between renames.
  The app got ID 2 and mirroring continued. Both successful ID widenings
  generated 2,147,483,648 after the retired table was dropped.
- The default suite passed 179 tests in 17.55 seconds, including 23 swap
  cases. Two opt-in autovacuum probes skipped. Confirmed `swap_test` gone.

**Week 3, Step 1 — verification passed and pushed to main at 0e6d7b8.**
The quiz covered equal counts
with different data, false mismatches across snapshots and whole-batch
rollback. All 48 focused regression tests passed in 4.38 seconds.

- `shadowswap.verify.verify(owner, run)` checks one snapshot of both
  tables while mirroring stays active. It raises `VerificationError`
  with counts and the smallest bad key. Run
  `python3.13 -m shadowswap.verify SCHEMA TABLE RUN_ID` on a retained
  migration after the copier releases the guard. A pass describes only
  that snapshot. No checkpoint or migration phase changes.
- Caught a wrong value on 2, missing 5 and extra 99 separately and
  together. With all three planted, both tables still had three rows.
  Tests also cover NULLs, generated values, a widened quoted key,
  uncommitted changes, lock retry and replaced or disabled objects.
- A fresh 10M trial verified 10,000,001 rows per side in 2.468 s.
  During that call 187 writes started and completed. The second check
  after traffic drained matched all 10,000,000 remaining rows. All
  1,683 writes matched receipts. No errors or mismatches. Local evidence
  is in `runs/verify_3080ab7b3431/`. The trial schema was removed.
- Backfill alone now retries PostgreSQL deadlocks (`40P01`) alongside
  lock timeouts (`55P03`). A real two-session deadlock after the
  checkpoint write rolled back the whole batch. The app committed and a
  single retry succeeded. Both errors share the ten-attempt limit.
- The plan in `docs/INTERVIEW.md` now includes pre-swap ANALYZE and
  preserving original constraint and index names. The two isolated
  tests in `tests/test_shadow.py` exercise PostgreSQL behavior. The
  future swap still needs end-to-end tests for both, a real autovacuum
  timeout comparison, sequence handoff, waiting writers and crashes.
- All 158 tests passed in 121.94 seconds with both existing autovacuum
  probes enabled. The scratch schemas were gone afterward. Neither demo
  table had any user triggers.

## Week 2 handoff

### Step 8 follow-up — lock choice and control measurements

- The original lesson was pushed to GitHub main at 066cf1e. The
  follow-up changes `copy_batch()` to `FOR SHARE`. The original
  `FOR UPDATE` blocked two shared readers. Both now succeed with
  `NOWAIT` while updates and deletes still wait. All 41 backfill and
  recovery tests passed, including the multi-row conflict.
- `python3.13 -m shadowswap.backfill_trial --control-for PATH` accepts
  a backfill's `results.json`. It creates another full 10M copy with
  active triggers and repeats the arrival schedule without copying.
  Compare `slowest_during` for the matched windows. The overall peak
  can fall in warmup or cooldown.
- Three fresh backfills with `FOR SHARE` took 53.972, 55.466 and
  56.117 seconds. Median copy speed was 180,272 inserts/s, with
  178,181 inserts/s in the slowest run. The three trials logged
  22,558 requests, 16,914 verified writes, zero errors, zero lock
  retries and zero missing, extra or different rows.
- Median / worst per-window maximum was 162.94 / 251.33 ms during
  copying and 203.45 / 342.73 ms in the matched controls. Median p99
  was higher with copying (73.63 vs 13.32 ms). Pair 2 spanned a pause
  between sessions. See `runs/step8_pairs_90a575bc04bd/comparison.csv`
  and `docs/INTERVIEW.md`. The default suite passed 141 tests and
  skipped the two opt-in vacuum probes. All six trial schemas are gone.

### Week 2, Step 8 — original batched backfill

- `shadowswap/backfill.py` copies a guarded, mirroring run. Iterate
  `backfill(owner, run, batch_size=5000)` to commit one primary-key
  range at a time. After a restart, reacquire the guard, call
  `resume(owner, load_run(owner, schema, table, run_id))` and iterate
  from the returned run. Triggers stay active after the last batch.
- First reproduced a resurrected delete and an overwrite of 777 with 10.
  Ignoring primary-key conflicts fixed the stale update. Locking the
  source rows through commit also fixed the delete. Both app-first
  cases passed. The forced two-row clash made the copier roll back
  and retry once. The app committed both updates.
- A failed checkpoint rolled back the whole batch. A SIGKILL before
  commit left neither the copied row nor its key. Both survived a kill
  after commit. Recovery finished copying in both cases.
- `python3.13 -m shadowswap.backfill_trial` ran on one fresh 10M copy
  with four workers at 100 requests/s. In 58.190 s, 2,000 committed
  batches scanned 171,850 rows/s and inserted 171,833 rows/s. Slowest
  app request scheduled during copy was 225.504 ms. The overall maximum
  of 263.630 ms came afterward. Both include queue time.
- Zero errors in 7,820 requests. All 5,864 confirmed writes matched
  receipts. After traffic stopped, both tables held 10,000,004 rows
  with zero missing, extra or different rows. The runner removed its
  scratch schema and rechecked the unchanged seed. Local evidence is in
  `runs/backfill_add3b235d93a/`. This measured backfill only.
- All 140 tests passed in 86.06 seconds with both autovacuum probes
  enabled. The trial and test schemas were gone afterward. Neither
  `public.orders` nor `benchmark.orders` had user triggers.

### Week 2, Step 7 — migration state and recovery

- Passed and pushed to GitHub main at 40897d8.
- Each source schema has a `__shadowswap_runs` table. Shadow creation,
  trigger installation and pre-swap cleanup commit their state changes
  alongside the database objects. `last_key` starts at NULL. The recovery
  tests originally used one fixture row. Step 8 uses the real copier.
- Run `python3.13 -m shadowswap.recovery status SCHEMA TABLE` to find
  the active run ID. Use `resume SCHEMA TABLE RUN_ID` to finish installing
  triggers or validate an existing mirror. Use `abort SCHEMA TABLE RUN_ID`
  to remove the verified pre-swap objects and record the abort. Both
  commands reacquire the table guard. A detached mirror can only abort.
- Ten tests killed a disposable Python worker with SIGKILL. A separate
  walkthrough confirmed that an update to 777 cents still mirrored while
  the worker was dead. Fresh processes resumed and aborted. Both that
  update and a subsequent insert survived on the source.
- All 25 recovery tests passed. The full suite with both autovacuum
  experiments enabled passed 126 tests in 89.25 seconds.
- This step covers pre-swap recovery for the local admin role. It does
  not copy batches or recover a committed swap. Treat the metadata table
  as trusted migration data. Do not edit it by hand.

### Week 2, Step 6 — mirror triggers

- Passed and pushed to GitHub main at ae8e32f.
- `install_triggers()` in `shadowswap/triggers.py` installs two triggers
  on the guarded table. Inserts and updates mirror the full row with
  explicit IDs in the app transaction. Deletes use the old key. Reject
  key changes and TRUNCATE. Existing rows are still uncopied.
- For pre-swap abort, pass the returned `InstalledTriggers` to
  `remove_triggers()`. It verifies object IDs and definitions and leaves
  both tables intact. Step 7 now records these identities in PostgreSQL.
  The final swap still needs to recheck them.
- Trigger changes use up to ten attempts with rollback and backoff. Each
  lock wait is capped at 150 ms and half the session's `deadlock_timeout`.
  A separate 1,500 ms probe interrupted regular autovacuum on a disposable
  table. The swap decision is recorded in Week 3, Part 4.
- To include both real autovacuum tests on the local PostgreSQL 16 demo,
  run `SHADOWSWAP_VACUUM_TEST=1 python3.13 -m pytest -q -rP`. Allow two
  vacuum cycles. The comparison can interrupt vacuum on its scratch table.
- All 101 tests passed in 99.44 seconds with both probes enabled. The
  installer test verified that autovacuum completed. Both scratch schemas
  were gone afterward. No user triggers remained on either demo table.

### Week 2, Step 5 — empty shadow table

- Passed and pushed to GitHub main at 703d26d.
- `shadowswap/shadow.py` creates `orders__shadow` in the source schema.
  Check space first. Under a source read lock, check the guard's table
  ID again and repeat preflight. Create and widen the empty copy in one
  transaction with a local 150 ms lock timeout and bounded retries.
- Keep live ID generation on the source. The shadow identity sequence
  starts unused. Remove a copied serial key default before commit.
  Require explicit IDs when mirroring and copying. The eventual swap
  still needs sequence ownership, next-value and overflow tests.
- The 12 new tests passed. All 79 tests passed in 3.73 seconds. A separate
  walkthrough created an empty shadow while an app update was open.
  The app committed 777 cents for order 2 and the next insert got ID 4.
  Both scratch schemas were cleaned up. No demo or benchmark shadow was
  left behind.

### Week 2, Step 4 — one migration per table

- Passed and pushed to GitHub main at 875688a.
- `shadowswap/guard.py` opens a dedicated session for each run and tries
  a session advisory lock keyed by the table's object ID. A competing
  run gets `MigrationInProgress`. Use the yielded connection for migration
  work and stop if it disconnects. Each batch can use its own transaction.
- All 7 new tests passed. The full suite passed 67 tests in 3.07 seconds.
  A separate two-process check refused the second run, allowed an app
  update and reacquired the guard after abrupt process exit. The scratch
  table and schema were removed.
- The guard coordinates participating sessions only. A replacement table
  has a different object ID. Recheck identity before changing a live table.

### Week 2, Step 3 — disk space estimate

- Passed and pushed to GitHub main at 61497a4.
- `python3.13 -m shadowswap.disk` estimated 112.75 MiB of extra space for
  `public.orders`. Adding `--benchmark` estimated 1,120.06 MiB for
  `benchmark.orders`. Both passed the local Docker volume check without
  a prompt. These are planning estimates. No migration ran.
- Verified that the data directory and WAL share a filesystem and both
  demo tables and indexes use the default tablespace. The command assumes
  this project's Compose layout. A known shortage stops the check.
  Unknown capacity requires an explicit yes after the estimate.
- All 9 new tests passed. A forced lock wait rolled back before a
  successful retry. The full suite passed 60 tests in 3.23 seconds.
- Quiz follow-up found no retained source lock after the size function
  returned. An ordinary read did retain locks. Keep prompts outside
  the database transaction.

### Week 2, Step 2 — read-only dependency checks

- Passed and pushed to GitHub main at 267166b.
- Extended `preflight()` to refuse foreign keys in either direction,
  dependent views and materialized views, user triggers, nondefault
  privileges on tables, columns or owned sequences, and row-level
  security settings or policies. It reports the first blocker.
- Verified materialized views were already blocked. Added publication
  membership checks for explicit tables, whole schemas and all tables.
  Reject inheritance in both directions and explain partition refusals.
  The README lists v1 limits. All 28 preflight tests passed. The full
  suite passed 51 tests in 2.57 seconds.
- The result describes the catalog at check time. Recheck dependencies
  under the final lock before a future swap.

### Week 2, Step 1 — read-only preflight

- Passed and pushed to GitHub main at a330bfc.
- Step 1 checked the named table, integer target and single integer
  primary key in one catalog query. It returned the key name or
  explained the refusal.
- All 9 new tests passed. The full suite passed 32 tests in 2.21 seconds.
  Compared rows, schema objects, constraints and identity sequence state
  before and after success and seven refusals. An empty table in another
  schema returned its own key. Both test schemas rolled back.
- The quiz covered why a sample row cannot identify a primary key and
  how using part of a composite key can skip rows or update the wrong row.
- Test a concurrent delete and a newer update before trusting the copy.

### Open issues

- The snapshot check can stop the swap under sustained traffic. Keep
  reporting refusals separately from timeouts and failed application writes.
- Trial 2's blocking process is unknown. Capture blocking PIDs and
  granted locks during future waits. Never cancel application sessions
  or disable maintenance to make a trial pass.
- The original ALTER baseline predates the single retry. Use the same
  retry behavior on both paths for a new comparison.
- The online path still needs a comparison under the same fixed-rate load.

## Week 1, Step 5 — plain ALTER baseline

### Done

- Pushed Step 4 to GitHub main at 9c65550. The suite now passes 23 tests.
- Measured three integer-to-bigint changes to amount on independent 10M-row
  copies. Four workers shared 100 scheduled requests per second, starting
  10 seconds before the rewrite and continuing for 10 seconds after it.
- Local results are in `runs/baseline_1e96edef8f91/`. See `summary.csv`,
  `results.json`, and the per-trial JSONL requests, JSON report and CSV
  receipts. Successful runs are 1, 2b and 3. Trial 2 exhausted five 150 ms
  lock waits and is excluded. Its recorded requests and receipts are saved.
- Independently checked arrival times, longest gaps, slowest requests and
  all 6,292 write receipts for the completed trials. No final-row mismatches.
  Verified the original rows, types and sequence before and after. Removed
  the disposable trial tables only after checking their data.
- The monitor shows the last recorded trial. The load generator has stopped.
- Trial 2 evidence is in `runs/baseline_1e96edef8f91/trial-2-postgresql.log`.
  A four-client replay succeeded before maintenance started. Its samples
  are in `runs/diag_442bb35d1574/locks.ndjson`. A separate controlled test
  waited for automatic vacuuming. All five waits named an autovacuum worker
  as blocker. See `runs/probe_df6923e1e3c1/blockers.ndjson` and
  `observations.json` there. Neither experiment counts as a baseline trial.
  Both scratch schemas were removed and the original seed rechecked.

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

### Limitations

Receipts and log files grow with traffic. Ctrl+C drains in-flight queries. A hard kill can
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
