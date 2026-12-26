# ShadowSwap

ShadowSwap is a local experiment in widening a PostgreSQL integer column to
bigint while an application keeps reading and writing. The goal is to compare
a plain `ALTER TABLE` with a copy kept in sync by triggers, followed by a
short table swap.

**In progress.** The demo database, seed and load generator are ready. The migration tool
and performance comparison are still ahead. Use a disposable local database.

## Run locally

Use Docker Compose, Python 3.12 or newer, psycopg 3 and pytest. The commands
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

## Generate traffic

```sh
python3 -m shadowswap.load --operations 20
```

One connection alternates random reads and **real one-cent increases** on
`public.orders`. Add `--benchmark` to target `benchmark.orders` instead.
Each update commits together with a record in the same schema's
`load_writes` table. The run ID is the filename stem of the local
`runs/<run_id>.jsonl` file. Each line stores the operation number, start
time, latency and outcome. An interrupted run may lack a final client event.
Check the database record before retrying an uncertain write.

See [progress](PROGRESS.md) and [design notes](docs/INTERVIEW.md) for
verification results and trade-offs.
