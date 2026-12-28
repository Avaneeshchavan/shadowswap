# Try a crash, resume and abort

Run these blocks from the repository root in the **same zsh terminal**.
Use the existing local Compose database. Each attempt creates a fresh
schema. Keep this terminal open so the shell remembers the process and
run IDs. The hard kill targets only the Python copier launched below.

## 1. Set up two disposable tables

```sh
docker compose up --pull never --wait
source examples/cli_lab.zsh
```

## 2. Start a copy, inspect it and kill the worker midway

The [helper](../examples/cli_lab.zsh) launches
`python3.13 -m shadowswap run "$lab" orders amount --batch-size 100 --throttle`
in the background, saves its PID and waits for the halfway checkpoint.
It runs `status`, sends `kill -KILL "$worker"` to the copier, reads the
run ID from the log and runs `status` again. The CLI keeps copying
while status runs, so the final checkpoint can be higher. If the worker
finishes early, the helper stops without sending a signal.

```sh
shadowswap_interrupt_copy orders
```

A killed-job message is expected. Check for `phase=mirroring` and a
nonempty `last_key`. If a block fails, stop and inspect its output.

## 3. Write while the CLI is down, then resume

```sh
shadowswap_lab_sql <<'SQL'
UPDATE :"lab".orders SET amount = 777 WHERE id = 2;
SELECT id, amount FROM :"lab".orders__shadow WHERE id = 2;
SQL
python3.13 -m shadowswap resume "$lab" orders "$run_id" --throttle
python3.13 -m shadowswap status "$lab" orders "$run_id"
shadowswap_lab_sql <<'SQL'
SELECT id, amount, pg_typeof(amount) FROM :"lab".orders WHERE id = 2;
SQL
```

Expect 777 on the mirror, then `phase=swapped` and 777 as a bigint.
The original remains at `orders__old`. The batch size returns to 5,000.

## 4. Abort a separate interrupted copy

Abort works only before the swap. Use the second table so the first
migration stays committed. The helper updates `run_id` for this run.

```sh
shadowswap_interrupt_copy spare
python3.13 -m shadowswap abort "$lab" spare "$run_id"
python3.13 -m shadowswap status "$lab" spare "$run_id"
shadowswap_lab_sql <<'SQL'
SELECT count(*), pg_typeof(max(amount)) FROM :"lab".spare;
SQL
```

Expect `phase=aborted`, 200,000 rows and an integer amount.

## 5. Optional cleanup

Check that the printed schema is the one created in step 1. This drops
that lab, including the retired table and migration records.

```sh
echo "$lab"
if [[ "$lab" =~ '^cli_lab_[0-9a-f]{12}$' ]]; then
    shadowswap_lab_sql <<'SQL'
DROP SCHEMA :"lab" CASCADE;
SQL
fi
```
