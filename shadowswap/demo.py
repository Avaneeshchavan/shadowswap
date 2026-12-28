"""Show a real integer ID migration under traffic in a disposable Compose project."""

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import sleep

import uvicorn
from fastapi import HTTPException, Request

from shadowswap import baseline, dashboard
from shadowswap.db import connect_demo, demo_env
from shadowswap.end_to_end import verify_identity
from shadowswap.load import run_load
from shadowswap.seed import seed_orders
from shadowswap.state import load_run, run_history


@contextmanager
def database(project):
    """Give the demo its own database, credentials, volume and loopback port."""
    with TemporaryDirectory() as directory:
        secret = Path(directory) / "password"
        secret.write_text(secrets.token_urlsafe(32))
        os.environ.update(COMPOSE_PROJECT_NAME=project,
                          COMPOSE_FILE=str(Path("compose.yaml").resolve()),
                          SHADOWSWAP_DEMO_SECRET=str(secret), SHADOWSWAP_DEMO_PORT="0")
        compose = ["docker", "compose", "-p", project]
        try:
            subprocess.run([*compose, "up", "--wait", "db"], check=True)
            address = subprocess.check_output([*compose, "port", "db", "5432"], text=True)
            host, port = address.strip().rsplit(":", 1)
            if host != "127.0.0.1" or not int(port):
                raise RuntimeError("Expected a private loopback database port")
            os.environ["SHADOWSWAP_DEMO_PORT"] = port
            yield
        finally:
            subprocess.run([*compose, "down", "--volumes"], check=True)


class Demo(dashboard.Monitor):
    def __init__(self, folder, rows):
        super().__init__(folder, traffic=folder / "traffic.jsonl")
        self.traffic.touch()
        self.rows = rows
        self.action = Event()
        self.state = {}
        self.update("Starting traffic")

    def update(self, phase, key=0, button=None, **details):
        self.state = dict(phase=phase, rows=self.rows, key=key, button=button, **details)

    def snapshot(self, window, now):
        metrics = super().snapshot(window, now)
        return dict(metrics, demo=self.state) if metrics else None

    def control(self, action: str, request: Request):
        if (request.url.hostname != "127.0.0.1"
                or request.headers.get("X-ShadowSwap") != "demo"):
            raise HTTPException(403)
        if action != self.state["button"]:
            raise HTTPException(409, "Migration phase changed")
        self.action.set()


@contextmanager
def graph(demo, headless):
    dashboard.monitor = demo
    dashboard.app.post("/api/demo/{action}")(demo.control)
    with socket.create_server(("127.0.0.1", 0)) as sock:
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/?demo"
        server = uvicorn.Server(uvicorn.Config(dashboard.app, log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            while not server.started:
                if not thread.is_alive():
                    raise RuntimeError("Dashboard failed to start")
                sleep(.02)
            print(f"Live graph   {url}", flush=True)
            if not headless:
                webbrowser.open(url)
            yield
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def migrate(demo, admin, automatic):
    # Small batches make progress visible. Kill only our own real CLI child.
    cli = [sys.executable, "-m", "shadowswap"]
    command = ["run", "demo", "orders", "id"]
    stopped = None
    with (demo.folder / "cli.log").open("x") as log:
        while True:
            args = [*cli, *command, "--throttle", "--batch-size", "20"]
            child = subprocess.Popen(args, stdout=subprocess.PIPE, text=True, env=demo_env())
            try:
                for line in child.stdout:
                    print(line, end="", file=log, flush=True)
                    if line.startswith("Analyzing"):
                        demo.update("Analyzing, verifying and swapping", demo.rows)
                    if not line.startswith("Copied batch"):
                        continue
                    key = int(line.split("last_key=")[1].split()[0])
                    can_stop = stopped is None and key < demo.rows
                    demo.update("Resumed" if stopped else "Copying", min(key, demo.rows),
                                "kill" if can_stop else None)
                    if can_stop and (demo.action.is_set() or automatic and key >= demo.rows // 2):
                        child.kill()
                        break
                else:
                    if child.wait():
                        raise RuntimeError("Migration failed. See the CLI output.")
                    break
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait()
                child.stdout.close()

            # The last printed line can lag the committed checkpoint.
            stopped = load_run(admin, "demo", "orders")
            if stopped.phase != "mirroring" or not stopped.last_key:
                raise RuntimeError("Expected an active mirror after stopping the CLI")
            before, = admin.execute("SELECT count(*) FROM load_writes").fetchone()
            demo.action.clear()
            demo.update("Copier killed · traffic continues", stopped.last_key, "resume")
            print(f"Killed CLI at committed key {stopped.last_key}. Run {stopped.run_id}")
            demo.action.wait(timeout=4 if automatic else None)
            after, = admin.execute("SELECT count(*) FROM load_writes").fetchone()
            print(f"Resuming {stopped.run_id} after {after - before} more writes")
            demo.update("Resuming", stopped.last_key)
            command = ["resume", "demo", "orders", str(stopped.run_id)]

    run, = run_history(admin, "demo", "orders")
    if run.phase != "swapped" or (stopped and run.run_id != stopped.run_id):
        raise RuntimeError("Unexpected migration state")
    return dict(run_id=str(run.run_id), checkpoint=stopped.last_key if stopped else None,
                writes_while_stopped=after - before if stopped else 0,
                old_oid=run.source_oid, live_oid=run.shadow_oid)


def run(demo, automatic):
    with ExitStack() as stack:
        admin = stack.enter_context(connect_demo())
        admin.autocommit = True
        admin.execute("SET lock_timeout = '150ms'")
        admin.execute("CREATE SCHEMA demo")
        admin.execute("SET search_path TO demo")
        seed_orders(admin, demo.rows)
        clients = [stack.enter_context(connect_demo()) for _ in range(4)]
        for client in clients:
            client.autocommit = True
            client.execute("SET search_path TO demo")
        marker = demo.traffic.with_suffix(".active")
        marker.touch()
        stop = Event()
        try:
            with demo.traffic.open("w") as output, ThreadPoolExecutor(1) as pool:
                traffic = pool.submit(run_load, clients, demo.folder.name, None, output, stop)
                try:
                    sleep(3)
                    if traffic.done():
                        traffic.result()
                    report = migrate(demo, admin, automatic)
                    demo.update("Swapped · checking new writes", demo.rows)
                    sleep(3)
                finally:
                    stop.set()
                errors, missing = traffic.result()
        finally:
            marker.unlink(missing_ok=True)

        events = [json.loads(line) for line in demo.traffic.read_text().splitlines()]
        verified = baseline.verify(admin, events, demo.folder / "receipts.csv", seed_rows=demo.rows)
        live, retired, kind = admin.execute("""
            SELECT tableoid, 'orders__old'::regclass::oid, pg_typeof(id)::text FROM orders LIMIT 1
        """).fetchone()
        if ((live, retired, kind) != (report["live_oid"], report["old_oid"], "bigint")
                or not any(e.get("table_oid") == live for e in events)
                or missing or any(e["status"] != "ok" for e in events)):
            raise RuntimeError("Write or cutover checks failed")
        highest = max(e["order_id"] for e in events if e["action"] == "insert")
        report.update(rows=demo.rows, requests=len(events), verified=verified, recovered=errors,
                      identity=verify_identity(admin, highest))
        baseline.save(demo.folder / "results.json", report)
        demo.update("Verified · id is bigint", demo.rows, verified=verified, recovered=errors,
                    checkpoint=report["checkpoint"], extra=report["writes_while_stopped"])
        print(f"Verified {verified} writes. {errors} recovered errors. No mismatches.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kill", action="store_true", help="kill halfway and resume after four seconds")
    parser.add_argument("--headless", action="store_true", help="print the URL and exit after verification")
    parser.add_argument("--rows", type=int, default=50_000, help="seed rows (default 50000)")
    args = parser.parse_args()
    if not 1000 <= args.rows <= 10_000_000:
        parser.error("choose 1000 to 10000000 rows")
    name = "demo_" + secrets.token_hex(6)
    folder = Path("runs") / name
    folder.mkdir(parents=True)
    print(f"Seeding {args.rows:,} disposable rows. Evidence in {folder}")
    demo = Demo(folder, args.rows)
    with graph(demo, args.headless):
        with database(name):
            run(demo, args.kill)
        if not args.headless:
            print("Database removed. Press Ctrl+C to close the graph.")
            Event().wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
