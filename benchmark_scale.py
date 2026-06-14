"""
Large-scale batch + online coexistence benchmark (run against the 10M-row table).

At 100k rows everything fits comfortably in cache and simple point-lookups /
small aggregations mostly measure each engine's protocol/index overhead — the
regime where a mature B-tree engine's raw speed dominates (see benchmark.py).
At 10M rows the picture changes: large scans no longer fit in memory/cache,
and "run a big batch job without starving online traffic" becomes a real
architectural problem rather than a theoretical one.

Two scenarios, both pulled directly from Tsurugi's documented design goals
("batch processing and analytics jobs running concurrently with high-throughput
online transaction processing on the same database, without compromise"):

  1. large_scan      — a wide-range aggregation that must touch a large
                       fraction of a 10M-row table (no useful index for the
                       predicate). Tests raw scan/aggregation throughput at a
                       scale that exceeds easy caching.

  2. coexistence     — a long-running batch job (large bulk insert/scan) runs
                       on dedicated worker threads WHILE a separate pool of
                       "online" threads continuously issues point-lookups.
                       The metric that matters is NOT the batch job's speed in
                       isolation — it's whether the online point-lookups keep
                       their latency profile *while the batch runs*, vs. their
                       isolated baseline. A big latency blowup under load means
                       the engine can't really do "batch + online" at once.

Run:
    uv run python benchmark_scale.py
"""
import json
import os
import random
import threading
import time
import uuid
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from rich.console import Console
from rich.table import Table
from rich import box

from lib.db_utils import make_pg_connection, make_es_client, make_connection
import tsurugi_dbapi as tsurugi

console = Console()

DATA_DIR = Path(__file__).parent / "data"
IDS_PATH = DATA_DIR / "loaded_ids.json"

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
SCAN_SAMPLES = int(os.getenv("SCALE_SCAN_SAMPLES", "10"))          # repetitions of the large scan, per engine

ONLINE_WORKERS = int(os.getenv("SCALE_ONLINE_WORKERS", "8"))        # concurrent point-lookup threads during coexistence
ONLINE_DURATION_S = float(os.getenv("SCALE_ONLINE_DURATION_S", "30"))  # how long online traffic runs (baseline and loaded)

BATCH_ROWS = int(os.getenv("SCALE_BATCH_ROWS", "200000"))           # rows in the concurrent batch insert job

console_lock = threading.Lock()
Sample = namedtuple("Sample", ["db", "phase", "latency_ms"])


# ---------------------------------------------------------------------------
# Per-engine primitives
# ---------------------------------------------------------------------------

def _make_record() -> dict:
    return {
        "id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "amount": round(random.uniform(0.0, 10_000.0), 2),
        "message_text": f"scale benchmark batch row {random.randint(0, 999_999)}",
    }


class ScaleRunner:
    db_name: str

    def __init__(self) -> None:
        self._local = threading.local()

    def get_conn(self):
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = self._connect()
        return self._local.conn

    def _connect(self):
        raise NotImplementedError

    def large_scan(self) -> float:
        """A wide aggregation that must scan a large slice of the table."""
        raise NotImplementedError

    def point_lookup(self, record_id: str) -> float:
        raise NotImplementedError

    def batch_insert(self, n_rows: int) -> float:
        """Insert n_rows in as few round-trips / transactions as the engine favors."""
        raise NotImplementedError


class PostgresScaleRunner(ScaleRunner):
    db_name = "PostgreSQL"

    def _connect(self):
        conn = make_pg_connection()
        conn.autocommit = True
        return conn

    def large_scan(self) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        with conn.cursor() as cur:
            # amount is uniformly random in [0, 10000); > 100 matches ~99% of
            # rows — forces a near-full scan/aggregation regardless of any index.
            cur.execute("SELECT COUNT(*), AVG(amount) FROM logs WHERE amount > 100")
            cur.fetchone()
        return (time.monotonic() - t0) * 1000

    def point_lookup(self, record_id: str) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        with conn.cursor() as cur:
            cur.execute("SELECT id, ts, amount, message_text FROM logs WHERE id = %s", (record_id,))
            cur.fetchone()
        return (time.monotonic() - t0) * 1000

    def batch_insert(self, n_rows: int) -> float:
        import psycopg2.extras
        conn = self.get_conn()
        records = [_make_record() for _ in range(n_rows)]
        rows = [(r["id"], r["timestamp"], r["amount"], r["message_text"]) for r in records]
        t0 = time.monotonic()
        with conn.cursor() as cur:
            psycopg2.extras.execute_values(
                cur, "INSERT INTO logs (id, ts, amount, message_text) VALUES %s",
                rows, page_size=5000,
            )
        return (time.monotonic() - t0) * 1000


class ElasticsearchScaleRunner(ScaleRunner):
    db_name = "Elasticsearch"

    def _connect(self):
        return make_es_client()

    def large_scan(self) -> float:
        es = self.get_conn()
        t0 = time.monotonic()
        es.search(
            index="logs", size=0,
            query={"range": {"amount": {"gt": 100}}},
            aggs={"avg_amount": {"avg": {"field": "amount"}}},
        )
        return (time.monotonic() - t0) * 1000

    def point_lookup(self, record_id: str) -> float:
        es = self.get_conn()
        t0 = time.monotonic()
        es.get(index="logs", id=record_id)
        return (time.monotonic() - t0) * 1000

    def batch_insert(self, n_rows: int) -> float:
        from elasticsearch import helpers as es_helpers
        es = self.get_conn()
        records = [_make_record() for _ in range(n_rows)]
        t0 = time.monotonic()

        def _doc_gen():
            for r in records:
                yield {"_index": "logs", "_id": r["id"], "_source": r}

        for ok, info in es_helpers.streaming_bulk(es, _doc_gen(), chunk_size=2000, raise_on_error=False):
            if not ok:
                raise RuntimeError(f"ES bulk insert failed: {info}")
        return (time.monotonic() - t0) * 1000


class TsurugiScaleRunner(ScaleRunner):
    db_name = "Tsurugi"

    def _connect(self):
        return make_connection()

    def large_scan(self) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.RTX)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*), AVG(amount) FROM logs WHERE amount > 100")
        cur.fetchone()
        conn.commit()
        return (time.monotonic() - t0) * 1000

    def point_lookup(self, record_id: str) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.RTX)
        cur = conn.cursor()
        cur.execute("SELECT id, ts, amount, message_text FROM logs WHERE id = ?", (record_id,))
        cur.fetchone()
        conn.commit()
        return (time.monotonic() - t0) * 1000

    def batch_insert(self, n_rows: int) -> float:
        conn = self.get_conn()
        records = [_make_record() for _ in range(n_rows)]
        t0 = time.monotonic()
        try:
            conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
            cur = conn.cursor()
            for r in records:
                cur.execute(
                    "INSERT INTO logs (id, ts, amount, message_text) VALUES (?, ?, ?, ?)",
                    (r["id"], r["timestamp"], float(r["amount"]), r["message_text"][:999]),
                )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        return (time.monotonic() - t0) * 1000


# ---------------------------------------------------------------------------
# Scenario 1 — large scan
# ---------------------------------------------------------------------------

def run_large_scan(runner: ScaleRunner, samples: int) -> list[float]:
    latencies = []
    for _ in range(samples):
        latencies.append(runner.large_scan())
    return latencies


# ---------------------------------------------------------------------------
# Scenario 2 — batch + online coexistence
# ---------------------------------------------------------------------------

def _online_traffic(runner: ScaleRunner, id_pool: list[str], duration_s: float,
                     out: list, stop_event: threading.Event) -> None:
    runner.get_conn()
    t_end = time.monotonic() + duration_s
    while time.monotonic() < t_end and not stop_event.is_set():
        rid = random.choice(id_pool)
        try:
            out.append(runner.point_lookup(rid))
        except Exception:
            pass


def measure_online_baseline(runner: ScaleRunner, id_pool: list[str]) -> list[float]:
    """Online point-lookup latency with NO concurrent batch job -- the reference point."""
    latencies: list[float] = []
    lock = threading.Lock()
    stop_event = threading.Event()

    def _w():
        local = []
        _online_traffic(runner, id_pool, ONLINE_DURATION_S, local, stop_event)
        with lock:
            latencies.extend(local)

    with ThreadPoolExecutor(max_workers=ONLINE_WORKERS) as pool:
        futs = [pool.submit(_w) for _ in range(ONLINE_WORKERS)]
        for f in as_completed(futs):
            f.exception()
    return latencies


def measure_online_under_batch(runner: ScaleRunner, id_pool: list[str], batch_rows: int):
    """Online point-lookup latency WHILE a large batch insert runs concurrently.

    Returns (online_latencies, batch_elapsed_s, batch_error).
    """
    latencies: list[float] = []
    lock = threading.Lock()
    stop_event = threading.Event()
    batch_result: dict = {}

    def _online_worker():
        local = []
        # Run online traffic until the batch finishes (bounded by a generous cap
        # so a stuck batch can't hang the benchmark forever).
        t_cap = time.monotonic() + max(ONLINE_DURATION_S * 4, 120)
        while not stop_event.is_set() and time.monotonic() < t_cap:
            rid = random.choice(id_pool)
            try:
                local.append(runner.point_lookup(rid))
            except Exception:
                pass
        with lock:
            latencies.extend(local)

    def _batch_worker():
        t0 = time.monotonic()
        try:
            runner.batch_insert(batch_rows)
            batch_result["elapsed_s"] = time.monotonic() - t0
        except Exception as exc:
            batch_result["error"] = str(exc)[:200]
        finally:
            stop_event.set()

    with ThreadPoolExecutor(max_workers=ONLINE_WORKERS + 1) as pool:
        batch_fut = pool.submit(_batch_worker)
        online_futs = [pool.submit(_online_worker) for _ in range(ONLINE_WORKERS)]
        for f in as_completed([batch_fut] + online_futs):
            f.exception()

    return latencies, batch_result.get("elapsed_s"), batch_result.get("error")


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def _pct(latencies: list[float], q: float) -> float:
    if not latencies:
        return float("nan")
    return float(pd.Series(latencies).quantile(q))


def print_scan_table(rows: list[dict]) -> None:
    table = Table(title="Large Scan (COUNT + AVG over ~99% of a 10M-row table)", box=box.ROUNDED)
    table.add_column("DB", style="bold")
    table.add_column("Samples", justify="right")
    table.add_column("Avg (s)", justify="right")
    table.add_column("Min (s)", justify="right")
    table.add_column("Max (s)", justify="right")
    for row in rows:
        lat = pd.Series(row["latencies_ms"]) / 1000.0
        table.add_row(row["db"], str(len(lat)), f"{lat.mean():.2f}", f"{lat.min():.2f}", f"{lat.max():.2f}")
    console.print(table)


def print_coexistence_table(rows: list[dict]) -> None:
    table = Table(title="Batch + Online Coexistence -- point-lookup latency, with vs. without a concurrent batch job", box=box.ROUNDED)
    table.add_column("DB", style="bold")
    table.add_column("Phase")
    table.add_column("N", justify="right")
    table.add_column("Avg (ms)", justify="right")
    table.add_column("P50 (ms)", justify="right")
    table.add_column("P99 (ms)", justify="right")
    table.add_column("Slowdown vs baseline", justify="right")

    baselines = {}
    for row in rows:
        if row["phase"] == "baseline (no batch)":
            baselines[row["db"]] = pd.Series(row["latencies_ms"]).mean()

    prev_db = None
    for row in rows:
        lat = pd.Series(row["latencies_ms"])
        db_label = row["db"] if row["db"] != prev_db else ""
        slowdown = ""
        if row["phase"] != "baseline (no batch)" and row["db"] in baselines and baselines[row["db"]] > 0:
            slowdown = f"{lat.mean() / baselines[row['db']]:.1f}x"
        table.add_row(
            db_label, row["phase"], f"{len(lat):,}",
            f"{lat.mean():.2f}", f"{lat.quantile(0.50):.2f}", f"{lat.quantile(0.99):.2f}",
            slowdown,
        )
        prev_db = row["db"]
    console.print(table)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    if not IDS_PATH.exists():
        console.print(f"[red]Error:[/red] {IDS_PATH} not found. Run ingest.py first.")
        return
    id_pool: list[str] = json.loads(IDS_PATH.read_text())
    console.print(f"[dim]Loaded {len(id_pool):,} ids for point-lookup sampling[/dim]\n")

    runners = [PostgresScaleRunner(), ElasticsearchScaleRunner(), TsurugiScaleRunner()]

    # ---- Scenario 1: large scan ----
    console.rule("[bold]Scenario 1 -- Large Scan[/bold]")
    console.print(
        "[dim]COUNT(*) + AVG(amount) WHERE amount > 100 -- matches ~99% of rows, "
        "forcing a near-full-table aggregation. At 10M rows this no longer fits "
        "comfortably in cache, so this measures real scan throughput rather than "
        "buffer-cache hits.[/dim]\n"
    )
    scan_rows = []
    for runner in runners:
        console.print(f"[bold]{runner.db_name}[/bold] -- running {SCAN_SAMPLES} scans…", end=" ")
        latencies = run_large_scan(runner, SCAN_SAMPLES)
        console.print(f"done (avg {sum(latencies)/len(latencies)/1000:.2f}s)")
        scan_rows.append({"db": runner.db_name, "latencies_ms": latencies})
    console.print()
    print_scan_table(scan_rows)

    # ---- Scenario 2: batch + online coexistence ----
    console.rule("\n[bold]Scenario 2 -- Batch + Online Coexistence[/bold]")
    console.print(
        f"[dim]For each engine: measure point-lookup latency from {ONLINE_WORKERS} "
        f"concurrent 'online' threads for {ONLINE_DURATION_S:.0f}s with no other load "
        f"(baseline), then again while a separate worker bulk-inserts {BATCH_ROWS:,} "
        "rows in one large batch job. The question: does online latency hold steady "
        "while the batch runs, or does the engine starve one workload to serve the "
        "other? This is exactly the 'batch + online coexistence' Tsurugi is designed "
        "around.[/dim]\n"
    )
    coexist_rows = []
    for runner in runners:
        console.print(f"[bold]{runner.db_name}[/bold]")
        console.print(f"  Baseline ({ONLINE_DURATION_S:.0f}s, no batch)…", end=" ")
        baseline = measure_online_baseline(runner, id_pool)
        console.print(f"done ({len(baseline):,} lookups, avg {sum(baseline)/len(baseline):.2f}ms)")
        coexist_rows.append({"db": runner.db_name, "phase": "baseline (no batch)", "latencies_ms": baseline})

        console.print(f"  Under concurrent batch insert of {BATCH_ROWS:,} rows…", end=" ")
        loaded, batch_elapsed, batch_err = measure_online_under_batch(runner, id_pool, BATCH_ROWS)
        if batch_err:
            console.print(f"[red]batch failed: {batch_err}[/red]")
        else:
            console.print(
                f"done ({len(loaded):,} lookups, avg {sum(loaded)/len(loaded):.2f}ms; "
                f"batch took {batch_elapsed:.1f}s)"
            )
        coexist_rows.append({"db": runner.db_name, "phase": "under concurrent batch", "latencies_ms": loaded})
        console.print()

    print_coexistence_table(coexist_rows)
    console.print(
        "\n[dim]'Slowdown vs baseline' = (avg latency under batch load) / (avg latency "
        "with no batch). Close to 1.0x means the engine truly runs both workloads "
        "side by side without compromise; a large multiple means the batch job "
        "starves online traffic.[/dim]"
    )


if __name__ == "__main__":
    main()
