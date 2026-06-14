"""
Benchmark PostgreSQL, Elasticsearch, and Tsurugi DB.

Read benchmark  — 3 operations under concurrent threads:
  - point_lookup  : fetch one record by exact id
  - aggregation   : SUM(amount) WHERE amount > threshold
  - fts           : full-text / keyword search on message_text

Write benchmark — concurrent OCC INSERT (Tsurugi's primary strength):
  - insert        : single-row OCC insert, one transaction per row

Run:
    python benchmark.py
"""
import json
import os
import random
import sys
import threading
import time
import uuid
from collections import deque, namedtuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from rich.console import Console
from rich.table import Table
from rich import box

from lib.db_utils import (
    make_pg_connection,
    make_es_client,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
#
# Note: Tsurugi is NOT benchmarked here. This module benchmarks PostgreSQL
# and Elasticsearch only. Tsurugi's numbers come from a native Rust harness
# (tsurugi_rust_bench/) which is invoked separately (in run_benchmarks.py)
# and merged into the results table from JSON.
#
# Fair comparison: every database uses the same worker count and the same
# rule — one OS thread per worker, one client connection per worker thread.
# READ_WORKERS is the shared knob (MAX_WORKERS is an accepted alias).
def _read_workers() -> int:
    return int(os.getenv("READ_WORKERS", os.getenv("MAX_WORKERS", "12")))


READ_WORKERS = _read_workers()
ITERATIONS_PER_THREAD = int(os.getenv("ITERATIONS_PER_THREAD", "100"))    # set to 5 for a quick smoke test

TSURUGI_RESULTS_PATH = Path(os.getenv(
    "TSURUGI_RESULTS_PATH",
    str(Path(__file__).parent / "data" / "tsurugi_ipc_results.json"),
))

# Write benchmark config — run after the read benchmark
WRITE_WORKERS = int(os.getenv("WRITE_WORKERS", "20"))             # concurrent OCC writers for all three DBs
WRITE_ITERATIONS = int(os.getenv("WRITE_ITERATIONS", "50"))          # inserts per worker thread

DATA_DIR = Path(__file__).parent / "data"
IDS_PATH = DATA_DIR / "loaded_ids.json"
KEYWORDS_PATH = DATA_DIR / "seed_keywords.json"
TS_BOUNDS_PATH = DATA_DIR / "ts_bounds.json"

console = Console()

# ---------------------------------------------------------------------------
# Time-series windows (sensor / monitoring scenario): aggregate a random
# 1-day slice of the dataset's time span. Bounds are recorded at ingest time.
# ---------------------------------------------------------------------------

_TS_BOUNDS: dict | None = None


def random_ts_window() -> tuple[str, str]:
    """A random 1-day [start, end) window inside the dataset's ts range,
    aligned to the hour, formatted to compare correctly as ISO-8601 in all
    three engines (PG timestamptz, ES date, Tsurugi VARCHAR lexicographic)."""
    global _TS_BOUNDS
    if _TS_BOUNDS is None:
        _TS_BOUNDS = json.loads(TS_BOUNDS_PATH.read_text())
    from datetime import datetime, timedelta
    lo = datetime.fromisoformat(_TS_BOUNDS["min"].replace("Z", "+00:00"))
    hi = datetime.fromisoformat(_TS_BOUNDS["max"].replace("Z", "+00:00"))
    span_h = max(int((hi - lo).total_seconds() // 3600) - 24, 1)
    start = (lo + timedelta(hours=random.randint(0, span_h))).replace(
        minute=0, second=0, microsecond=0
    )
    end = start + timedelta(days=1)
    fmt = "%Y-%m-%dT%H:%M:%S.000Z"
    return start.strftime(fmt), end.strftime(fmt)

# ---------------------------------------------------------------------------
# Result record + data helpers
# ---------------------------------------------------------------------------
Result = namedtuple("Result", ["db", "operation", "latency_ms"])


def _make_record() -> dict:
    """Generate a single fresh log record for write-benchmark inserts."""
    return {
        "id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "amount": round(random.uniform(0.0, 10_000.0), 2),
        "message_text": f"benchmark write {random.randint(0, 999_999)}",
    }


# ---------------------------------------------------------------------------
# Base runner
# ---------------------------------------------------------------------------

class BenchmarkRunner:
    """Abstract base: wraps thread-local connection creation and query timing."""

    db_name: str

    def __init__(self) -> None:
        self._local = threading.local()

    def get_conn(self):
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = self._connect()
        return self._local.conn

    def _connect(self):
        raise NotImplementedError

    def teardown(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def point_lookup(self, record_id: str) -> float:
        raise NotImplementedError

    def aggregation(self, threshold: float) -> float:
        raise NotImplementedError

    def fts(self, keyword: str) -> float:
        raise NotImplementedError

    def timeseries(self, window: tuple[str, str]) -> float:
        raise NotImplementedError

    def insert(self, record: dict) -> float:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# PostgreSQL runner
# ---------------------------------------------------------------------------

class PostgresRunner(BenchmarkRunner):
    db_name = "PostgreSQL"
    max_workers = READ_WORKERS

    def _connect(self):
        conn = make_pg_connection()
        conn.autocommit = True  # each query is its own txn for simplicity
        return conn

    def point_lookup(self, record_id: str) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, ts, amount, message_text FROM logs WHERE id = %s",
                (record_id,),
            )
            cur.fetchall()
        return (time.monotonic() - t0) * 1000

    def aggregation(self, threshold: float) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        with conn.cursor() as cur:
            cur.execute("SELECT SUM(amount) FROM logs WHERE amount > %s", (threshold,))
            cur.fetchone()
        return (time.monotonic() - t0) * 1000

    def fts(self, keyword: str) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM logs "
                "WHERE to_tsvector('english', message_text) @@ plainto_tsquery('english', %s)",
                (keyword,),
            )
            cur.fetchone()
        return (time.monotonic() - t0) * 1000

    def timeseries(self, window: tuple[str, str]) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*), AVG(amount) FROM logs WHERE ts >= %s AND ts < %s",
                window,
            )
            cur.fetchone()
        return (time.monotonic() - t0) * 1000

    def insert(self, record: dict) -> float:
        # autocommit=True means each statement commits immediately — no explicit commit needed
        conn = self.get_conn()
        t0 = time.monotonic()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO logs (id, ts, amount, message_text) VALUES (%s, %s, %s, %s)",
                (record["id"], record["timestamp"], record["amount"], record["message_text"]),
            )
        return (time.monotonic() - t0) * 1000


# ---------------------------------------------------------------------------
# Elasticsearch runner
# ---------------------------------------------------------------------------

class ElasticsearchRunner(BenchmarkRunner):
    db_name = "Elasticsearch"
    max_workers = READ_WORKERS

    def _connect(self):
        return make_es_client()

    def point_lookup(self, record_id: str) -> float:
        es = self.get_conn()
        t0 = time.monotonic()
        es.get(index="logs", id=record_id)
        return (time.monotonic() - t0) * 1000

    def aggregation(self, threshold: float) -> float:
        es = self.get_conn()
        t0 = time.monotonic()
        es.search(
            index="logs",
            size=0,
            query={"range": {"amount": {"gt": threshold}}},
            aggs={"total": {"sum": {"field": "amount"}}},
        )
        return (time.monotonic() - t0) * 1000

    def fts(self, keyword: str) -> float:
        es = self.get_conn()
        t0 = time.monotonic()
        es.search(
            index="logs",
            size=0,
            query={"match": {"message_text": keyword}},
            track_total_hits=True,
        )
        return (time.monotonic() - t0) * 1000

    def timeseries(self, window: tuple[str, str]) -> float:
        es = self.get_conn()
        t0 = time.monotonic()
        es.search(
            index="logs",
            size=0,
            query={"range": {"timestamp": {"gte": window[0], "lt": window[1]}}},
            aggs={"avg_amount": {"avg": {"field": "amount"}}},
            track_total_hits=True,
        )
        return (time.monotonic() - t0) * 1000

    def insert(self, record: dict) -> float:
        es = self.get_conn()
        t0 = time.monotonic()
        es.index(
            index="logs",
            id=record["id"],
            document={
                "id":           record["id"],
                "timestamp":    record["timestamp"],
                "amount":       record["amount"],
                "message_text": record["message_text"],
            },
        )
        return (time.monotonic() - t0) * 1000


# ---------------------------------------------------------------------------
# Workers
# ---------------------------------------------------------------------------

def run_worker(
    runner: BenchmarkRunner,
    id_pool: list[str],
    keyword_pool: list[str],
    results: deque,
    errors: list,
    iterations: int,
) -> None:
    for _ in range(iterations):
        record_id = random.choice(id_pool)
        threshold = random.uniform(1_000.0, 5_000.0)
        keyword = random.choice(keyword_pool)
        window = random_ts_window()

        for op_name, fn, arg in [
            ("point_lookup", runner.point_lookup, record_id),
            ("aggregation", runner.aggregation, threshold),
            ("fts", runner.fts, keyword),
            ("timeseries", runner.timeseries, window),
        ]:
            try:
                latency_ms = fn(arg)
                results.append(Result(runner.db_name, op_name, latency_ms))
            except Exception as exc:
                errors.append((runner.db_name, op_name, str(exc)))


def run_write_worker(
    runner: BenchmarkRunner,
    results: deque,
    errors: list,
    iterations: int,
) -> None:
    for _ in range(iterations):
        record = _make_record()
        try:
            latency_ms = runner.insert(record)
            results.append(Result(runner.db_name, "insert", latency_ms))
        except Exception as exc:
            errors.append((runner.db_name, "insert", str(exc)))


# ---------------------------------------------------------------------------
# Tsurugi results (loaded from the Rust harness)
# ---------------------------------------------------------------------------

def load_tsurugi_results(path: Path) -> tuple[list[Result], dict[tuple, float]]:
    """Load Tsurugi's benchmark numbers from the JSON file written by the
    Rust harness (tsurugi_rust_bench/).

    Expected format: a list of per-operation entries, each with the
    operation name, wall-clock seconds for that run, and a list of observed
    latencies in milliseconds, e.g.:
        [
          {"operation": "point_lookup", "wall_clock_s": 4.2, "latencies_ms": [0.4, 0.5, ...]},
          ...
        ]
    """
    if not path.exists():
        console.print(
            f"[yellow]Tsurugi results not found at {path} — "
            f"run the Rust harness via run_benchmarks.py. "
            f"Skipping Tsurugi in this report.[/yellow]"
        )
        return [], {}

    entries = json.loads(path.read_text())
    results: list[Result] = []
    wall_clock: dict[tuple, float] = {}
    for entry in entries:
        op = entry["operation"]
        wall_clock[("Tsurugi", op)] = float(entry["wall_clock_s"])
        for latency_ms in entry["latencies_ms"]:
            results.append(Result("Tsurugi", op, float(latency_ms)))
    return results, wall_clock


# ---------------------------------------------------------------------------
# Print results table
# ---------------------------------------------------------------------------

def print_results(results: deque, wall_clock: dict[tuple, float]) -> None:
    if not results:
        console.print("[red]No results collected.[/red]")
        return

    df = pd.DataFrame(list(results), columns=["db", "operation", "latency_ms"])

    table = Table(
        title="Benchmark Results",
        box=box.ROUNDED,
        show_header=True,
        header_style="bold",
    )
    table.add_column("DB", style="white", min_width=14)
    table.add_column("Operation", style="white", min_width=13)
    table.add_column("Count", justify="right", style="dim")
    table.add_column("QPS", justify="right", style="green")
    table.add_column("Avg (ms)", justify="right", style="cyan")
    table.add_column("P50 (ms)", justify="right", style="cyan")
    table.add_column("P95 (ms)", justify="right", style="yellow")
    table.add_column("P99 (ms)", justify="right", style="magenta")

    db_order = ["PostgreSQL", "Elasticsearch", "Tsurugi"]
    op_order = ["point_lookup", "aggregation", "fts", "timeseries", "insert"]

    prev_db = None
    for db in db_order:
        for op in op_order:
            subset = df[(df["db"] == db) & (df["operation"] == op)]["latency_ms"]
            if subset.empty:
                continue
            wc = wall_clock.get((db, op), 1.0)
            qps = len(subset) / wc if wc > 0 else 0.0
            row_db = db if db != prev_db else ""
            table.add_row(
                row_db,
                op,
                str(len(subset)),
                f"{qps:,.1f}",
                f"{subset.mean():.2f}",
                f"{subset.quantile(0.50):.2f}",
                f"{subset.quantile(0.95):.2f}",
                f"{subset.quantile(0.99):.2f}",
            )
            prev_db = db

    console.print(table)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    benchmark_mode = os.getenv("BENCHMARK_MODE", "all").lower()

    for path in (IDS_PATH, KEYWORDS_PATH):
        if not path.exists():
            console.print(
                f"[red]Error:[/red] {path} not found. "
                "Run [bold]generate_data.py[/bold] then [bold]ingest.py[/bold] first."
            )
            sys.exit(1)

    id_pool: list[str] = json.loads(IDS_PATH.read_text())
    keyword_pool: list[str] = json.loads(KEYWORDS_PATH.read_text())

    total_read_ops = READ_WORKERS * ITERATIONS_PER_THREAD * 4
    total_write_ops = WRITE_WORKERS * WRITE_ITERATIONS
    console.print(
        f"\n[bold]Benchmark starting[/bold] — "
        f"read: {READ_WORKERS} workers × {ITERATIONS_PER_THREAD} iters × 3 ops "
        f"= [cyan]{total_read_ops:,}[/cyan] queries/DB; "
        f"write: {WRITE_WORKERS} workers × {WRITE_ITERATIONS} inserts "
        f"= [cyan]{total_write_ops:,}[/cyan] inserts/DB\n"
    )
    console.print(
        "[dim]Fairness: one worker thread per concurrent client, one dedicated "
        "connection per worker (PG/ES via thread-local psycopg2/ES clients; "
        "Tsurugi via the Rust harness with one SqlClient per Tokio task). "
        "All three engines share READ_WORKERS / WRITE_WORKERS and use the same "
        "concurrency model; Tsurugi results merge from "
        f"{TSURUGI_RESULTS_PATH}. See docs/tsurugi-hands-on.html.[/dim]\n"
    )

    tsurugi_results, tsurugi_wall_clock = load_tsurugi_results(TSURUGI_RESULTS_PATH)
    read_ops = {"point_lookup", "aggregation", "fts", "timeseries"}
    write_ops = {"insert"}
    tsurugi_read_results = [r for r in tsurugi_results if r.operation in read_ops]
    tsurugi_write_results = [r for r in tsurugi_results if r.operation in write_ops]

    runners = [PostgresRunner(), ElasticsearchRunner()]
    all_results: deque = deque()
    all_errors: list = []
    wall_clock: dict[tuple, float] = {}

    if benchmark_mode in {"all", "read"}:
        # ── Read benchmark ────────────────────────────────────────────────────
        console.rule("[bold]Read Benchmark[/bold]")
        for runner in runners:
            db_name = runner.db_name
            console.print(f"\n[bold]{db_name}[/bold]")

            results_for_db: deque = deque()
            errors_for_db: list = []
            concurrency = getattr(runner, "max_workers", READ_WORKERS)

            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                # Pre-warm: establish all thread-local connections before the clock starts.
                # The executor reuses threads, so connections created here survive into the
                # benchmark phase below.
                console.print(f"  Pre-warming {concurrency} connections…", end=" ")
                warm_futs = [pool.submit(runner.get_conn) for _ in range(concurrency)]
                for f in as_completed(warm_futs):
                    if exc := f.exception():
                        console.print(f"\n  [yellow]Pre-warm error: {exc}[/yellow]")
                console.print("done.")

                t_start = time.monotonic()
                futures = [
                    pool.submit(
                        run_worker,
                        runner,
                        id_pool,
                        keyword_pool,
                        results_for_db,
                        errors_for_db,
                        ITERATIONS_PER_THREAD,
                    )
                    for _ in range(concurrency)
                ]
                for fut in as_completed(futures):
                    if exc := fut.exception():
                        console.print(f"  [red]Worker exception:[/red] {exc}")

            elapsed = time.monotonic() - t_start
            count = len(results_for_db)

            for op in ("point_lookup", "aggregation", "fts", "timeseries"):
                wall_clock[(db_name, op)] = elapsed

            all_results.extend(results_for_db)
            all_errors.extend(errors_for_db)

            console.print(
                f"  Finished in [cyan]{elapsed:.1f}s[/cyan] — "
                f"[green]{count:,}[/green] successful queries"
            )
            if errors_for_db:
                console.print(f"  [yellow]Errors:[/yellow] {len(errors_for_db)}")
                for db, op, msg in errors_for_db[:5]:
                    console.print(f"    [{db}/{op}] {msg}")

        all_results.extend(tsurugi_read_results)
        wall_clock.update(tsurugi_wall_clock)

        console.print()
        print_results(all_results, wall_clock)

        if all_errors:
            console.print(f"\n[yellow]Read errors: {len(all_errors)}[/yellow]")

    if benchmark_mode in {"all", "write"}:
        # ── Write benchmark (OCC INSERT — Tsurugi's primary strength) ────────
        console.print()
        console.rule("[bold]Write Benchmark — concurrent OCC INSERT[/bold]")
        console.print(
            f"  {WRITE_WORKERS} concurrent writers × {WRITE_ITERATIONS} inserts each "
            f"= [cyan]{WRITE_WORKERS * WRITE_ITERATIONS:,}[/cyan] inserts per DB\n"
        )

        write_runners = [PostgresRunner(), ElasticsearchRunner()]
        write_results: deque = deque()
        write_errors: list = []
        write_wall_clock: dict[tuple, float] = {}

        for runner in write_runners:
            db_name = runner.db_name
            console.print(f"[bold]{db_name}[/bold]")

            results_for_db = deque()
            errors_for_db = []

            with ThreadPoolExecutor(max_workers=WRITE_WORKERS) as pool:
                console.print(f"  Pre-warming {WRITE_WORKERS} connections…", end=" ")
                warm_futs = [pool.submit(runner.get_conn) for _ in range(WRITE_WORKERS)]
                for f in as_completed(warm_futs):
                    if exc := f.exception():
                        console.print(f"\n  [yellow]Pre-warm error: {exc}[/yellow]")
                console.print("done.")

                t_start = time.monotonic()
                futures = [
                    pool.submit(run_write_worker, runner, results_for_db, errors_for_db, WRITE_ITERATIONS)
                    for _ in range(WRITE_WORKERS)
                ]
                for fut in as_completed(futures):
                    if exc := fut.exception():
                        console.print(f"  [red]Worker exception:[/red] {exc}")

            elapsed = time.monotonic() - t_start
            write_wall_clock[(db_name, "insert")] = elapsed
            write_results.extend(results_for_db)
            write_errors.extend(errors_for_db)

            count = len(results_for_db)
            qps = count / elapsed if elapsed > 0 else 0
            console.print(
                f"  Finished in [cyan]{elapsed:.1f}s[/cyan] — "
                f"[green]{count:,}[/green] inserts, [bold]{qps:,.0f} QPS[/bold]"
            )
            if errors_for_db:
                console.print(f"  [yellow]Errors:[/yellow] {len(errors_for_db)}")
                for db, op, msg in errors_for_db[:3]:
                    console.print(f"    [{db}/{op}] {msg}")

        write_results.extend(tsurugi_write_results)
        write_wall_clock.update({k: v for k, v in tsurugi_wall_clock.items() if k[1] in write_ops})

        console.print()
        print_results(write_results, write_wall_clock)

        if write_errors:
            console.print(f"\n[yellow]Write errors: {len(write_errors)}[/yellow]")


if __name__ == "__main__":
    main()
