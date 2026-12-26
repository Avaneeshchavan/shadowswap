# ShadowSwap

ShadowSwap is a local experiment in widening a PostgreSQL integer column to
bigint while an application keeps reading and writing. The goal is to compare
a plain `ALTER TABLE` with a copy kept in sync by triggers, followed by a
short table swap.

**In progress.** The demo database, load generator and live monitor are ready.
The migration tool and performance comparison are still ahead. Use a
disposable local database.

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
Each line records one client outcome. A crash may leave a receipt without
a client event. Check receipts before retrying uncertain writes. Files and
receipts grow throughout a run.

The dashboard follows the most recently written run. Counts and latency
summaries cover the selected window. Each chart point groups requests by
the second they completed. Gaps mean there were no completions. Pausing
the view leaves the workload running.

See [progress](PROGRESS.md) and [design notes](docs/INTERVIEW.md) for
verification results and trade-offs.
