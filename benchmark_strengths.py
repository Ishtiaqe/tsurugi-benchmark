"""
Targeted benchmarks for Tsurugi's two headline architectural claims:

  1. "Designed for a many-core / in-memory environment"
  2. "Excellence in batch processing and long transactions"

Where benchmark.py and benchmark_scale.py measure general-purpose OLTP/OLAP
shapes (point lookups, aggregations, FTS — the regime where a mature B-tree
engine's raw single-threaded speed tends to dominate at small scale), this
module isolates the *specific* dimensions Tsurugi's docs claim as strengths
and tries to make each one observable in isolation:

  Scenario A — Parallel scan scaling ("many-core")
      Run the SAME large aggregation query at increasing concurrency
      (1, 4, 8, 12 simultaneous queries) and measure how *aggregate*
      throughput scales with the number of simultaneous queries. An engine
      that can truly exploit many cores should see throughput keep climbing
      (or at least hold steady) as concurrency rises toward the core count;
      an engine bottlenecked on a single executor/buffer-pool/JVM-heap will
      see per-query latency balloon roughly linearly with concurrency,
      leaving aggregate throughput flat or falling.

  Scenario B — In-memory working-set convergence ("in-memory")
      Run the same expensive query repeatedly (cold -> warm -> hot) and
      track how quickly + how far latency drops as the working set becomes
      resident. An engine whose execution model is fundamentally oriented
      around in-memory data structures should converge to a low, stable
      "hot" latency; one oriented around disk-resident pages with a cache
      on top will converge more slowly and to a higher floor (cache lookups,
      page-format overhead, etc., still cost something even when "hot").

  Scenario C — Long transaction vs. chunked commits ("long transactions")
      Insert the same N rows as (a) ONE long-running single-commit
      transaction vs. (b) many short chunked-commit transactions, for each
      engine. This directly tests the claim that Tsurugi handles long
      transactions *well* — an engine that penalizes long transactions
      (lock bloat, MVCC/vacuum pressure, WAL buildup, replica lag risk)
      should show the single-giant-transaction approach perform
      disproportionately worse (or simply fail/timeout) relative to its own
      chunked baseline; an engine built for it should show the giant
      transaction's per-row cost approach (or beat) the chunked approach,
      since it avoids repeated commit overhead entirely.

See docs/strengths-test-suite.md for full methodology, how to run each
scenario individually, and how to interpret + present the results.

Run:
    uv run python benchmark_strengths.py            # all scenarios
    uv run python benchmark_strengths.py --only a   # just parallel scan scaling
    uv run python benchmark_strengths.py --only b   # just in-memory convergence
    uv run python benchmark_strengths.py --only c   # just long-txn vs chunked
"""
import argparse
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
# Config (env-overridable so the suite can be re-run at different intensities
# in front of an audience without editing code)
# ---------------------------------------------------------------------------

# Scenario A — parallel scan scaling
SCAN_CONCURRENCIES = [int(x) for x in os.getenv("STRENGTHS_SCAN_CONCURRENCIES", "1,4,8,12").split(",")]
SCAN_REPEATS_PER_LEVEL = int(os.getenv("STRENGTHS_SCAN_REPEATS", "3"))   # queries issued per worker per level

# Scenario B — in-memory convergence
WARMUP_ROUNDS = int(os.getenv("STRENGTHS_WARMUP_ROUNDS", "8"))          # repetitions of the same query

# Scenario C — long transaction vs chunked commits
LONGTXN_ROWS = int(os.getenv("STRENGTHS_LONGTXN_ROWS", "300000"))       # rows per approach per engine
LONGTXN_CHUNK_SIZE = int(os.getenv("STRENGTHS_LONGTXN_CHUNK_SIZE", "2000"))  # rows per commit in chunked mode

console_lock = threading.Lock()


def _make_record() -> dict:
    return {
        "id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "amount": round(random.uniform(0.0, 10_000.0), 2),
        "message_text": f"strengths benchmark row {random.randint(0, 999_999)}",
    }


# ---------------------------------------------------------------------------
# Per-engine runners
#
# Each runner exposes the handful of primitives the three scenarios need.
# Connections are thread-local: each worker thread gets its own connection,
# matching how a real multi-client workload would be structured (no single
# connection is shared across concurrent queries — that would measure
# connection-serialization, not engine parallelism).
# ---------------------------------------------------------------------------

class StrengthsRunner:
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

    def heavy_query(self) -> float:
        """An aggregation expensive enough to be CPU/scan-bound, not network-bound."""
        raise NotImplementedError

    def insert_rows(self, rows: list[dict], chunk_size: int | None) -> float:
        """Insert `rows`. If chunk_size is None, do it as ONE transaction/request;
        otherwise commit every chunk_size rows. Returns elapsed milliseconds."""
        raise NotImplementedError

    def row_count(self) -> int:
        raise NotImplementedError

    def cleanup_inserted(self, prefix: str) -> None:
        """Remove rows inserted by insert_rows (identified by id prefix) so repeat
        runs start from a clean baseline."""
        raise NotImplementedError


class PostgresStrengthsRunner(StrengthsRunner):
    db_name = "PostgreSQL"

    def _connect(self):
        conn = make_pg_connection()
        conn.autocommit = True
        return conn

    def heavy_query(self) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        with conn.cursor() as cur:
            # amount > 100 matches ~99% of 10M rows -- forces a near-full scan +
            # aggregation; expensive enough to be CPU/IO-bound rather than
            # protocol-bound, which is what we want to stress here.
            cur.execute(
                "SELECT COUNT(*), AVG(amount), MIN(amount), MAX(amount) "
                "FROM logs WHERE amount > 100"
            )
            cur.fetchone()
        return (time.monotonic() - t0) * 1000

    def insert_rows(self, rows: list[dict], chunk_size: int | None) -> float:
        import psycopg2.extras
        conn = self.get_conn()
        conn.autocommit = (chunk_size is not None)  # commit per chunk, or hold one txn
        payload = [(r["id"], r["timestamp"], r["amount"], r["message_text"]) for r in rows]
        t0 = time.monotonic()
        try:
            with conn.cursor() as cur:
                if chunk_size is None:
                    psycopg2.extras.execute_values(
                        cur, "INSERT INTO logs (id, ts, amount, message_text) VALUES %s",
                        payload, page_size=5000,
                    )
                else:
                    for i in range(0, len(payload), chunk_size):
                        psycopg2.extras.execute_values(
                            cur, "INSERT INTO logs (id, ts, amount, message_text) VALUES %s",
                            payload[i:i + chunk_size], page_size=chunk_size,
                        )
            if not conn.autocommit:
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
        return (time.monotonic() - t0) * 1000

    def row_count(self) -> int:
        conn = self.get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM logs")
            return cur.fetchone()[0]

    def cleanup_inserted(self, prefix: str) -> None:
        conn = self.get_conn()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM logs WHERE message_text LIKE %s", (f"{prefix}%",))


class ElasticsearchStrengthsRunner(StrengthsRunner):
    db_name = "Elasticsearch"

    def _connect(self):
        return make_es_client()

    def heavy_query(self) -> float:
        es = self.get_conn()
        t0 = time.monotonic()
        es.search(
            index="logs", size=0,
            query={"range": {"amount": {"gt": 100}}},
            aggs={
                "avg_amount": {"avg": {"field": "amount"}},
                "min_amount": {"min": {"field": "amount"}},
                "max_amount": {"max": {"field": "amount"}},
            },
        )
        return (time.monotonic() - t0) * 1000

    def insert_rows(self, rows: list[dict], chunk_size: int | None) -> float:
        from elasticsearch import helpers as es_helpers
        es = self.get_conn()
        size = chunk_size or len(rows)

        def _doc_gen():
            for r in rows:
                yield {"_index": "logs", "_id": r["id"], "_source": r}

        t0 = time.monotonic()
        for ok, info in es_helpers.streaming_bulk(es, _doc_gen(), chunk_size=size, raise_on_error=False):
            if not ok:
                raise RuntimeError(f"ES bulk insert failed: {info}")
        return (time.monotonic() - t0) * 1000

    def row_count(self) -> int:
        es = self.get_conn()
        es.indices.refresh(index="logs")
        return es.count(index="logs")["count"]

    def cleanup_inserted(self, prefix: str) -> None:
        es = self.get_conn()
        es.delete_by_query(
            index="logs",
            query={"prefix": {"message_text": prefix}},
            conflicts="proceed",
            refresh=True,
        )


class TsurugiStrengthsRunner(StrengthsRunner):
    db_name = "Tsurugi"

    def _connect(self):
        return make_connection()

    def heavy_query(self) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        try:
            conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.RTX)
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*), AVG(amount), MIN(amount), MAX(amount) "
                "FROM logs WHERE amount > 100"
            )
            cur.fetchone()
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        return (time.monotonic() - t0) * 1000

    def insert_rows(self, rows: list[dict], chunk_size: int | None) -> float:
        conn = self.get_conn()
        t0 = time.monotonic()
        try:
            conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
            cur = conn.cursor()
            for i, r in enumerate(rows):
                cur.execute(
                    "INSERT INTO logs (id, ts, amount, message_text) VALUES (?, ?, ?, ?)",
                    (r["id"], r["timestamp"], float(r["amount"]), r["message_text"][:999]),
                )
                if chunk_size is not None and (i + 1) % chunk_size == 0:
                    conn.commit()
                    conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
                    cur = conn.cursor()
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        return (time.monotonic() - t0) * 1000

    def row_count(self) -> int:
        conn = self.get_conn()
        try:
            conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.RTX)
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM logs")
            n = cur.fetchone()[0]
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        return n

    def cleanup_inserted(self, prefix: str) -> None:
        conn = self.get_conn()
        try:
            conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
            cur = conn.cursor()
            cur.execute("DELETE FROM logs WHERE message_text LIKE ?", (f"{prefix}%",))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise


# ---------------------------------------------------------------------------
# Scenario A — parallel scan scaling
# ---------------------------------------------------------------------------
#
# At each concurrency level C: launch C worker threads, each issuing
# SCAN_REPEATS_PER_LEVEL heavy_query() calls back-to-back. Record every
# individual latency and the wall-clock for the whole level. Aggregate
# throughput = (C * SCAN_REPEATS_PER_LEVEL) / wall_clock_seconds.
#
# What "good many-core scaling" looks like: aggregate throughput keeps
# climbing as C goes 1 -> 4 -> 8 -> 12 (ideally close to linearly, bounded
# by the physical core count), while per-query latency grows much more
# slowly than C. What "poor scaling" looks like: per-query latency grows
# roughly proportionally with C (everything serializes somewhere), so
# aggregate throughput stays flat or declines past a low concurrency.

ScanLevelResult = namedtuple("ScanLevelResult", ["db", "concurrency", "latencies_ms", "wall_s"])


def run_scan_scaling(runner: StrengthsRunner, concurrencies: list[int], repeats: int) -> list[ScanLevelResult]:
    results = []
    for c in concurrencies:
        latencies: list[float] = []
        lock = threading.Lock()

        def _worker():
            local = []
            for _ in range(repeats):
                local.append(runner.heavy_query())
            with lock:
                latencies.extend(local)

        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=c) as pool:
            futs = [pool.submit(_worker) for _ in range(c)]
            for f in as_completed(futs):
                f.result()
        wall_s = time.monotonic() - t0
        results.append(ScanLevelResult(runner.db_name, c, latencies, wall_s))
    return results


def print_scan_scaling_table(results: list[ScanLevelResult]) -> None:
    table = Table(
        title="Scenario A -- Parallel Scan Scaling (aggregate throughput vs. concurrent queries)",
        box=box.ROUNDED,
    )
    table.add_column("DB", style="bold")
    table.add_column("Concurrency", justify="right")
    table.add_column("Queries", justify="right")
    table.add_column("Avg latency (s)", justify="right")
    table.add_column("P99 latency (s)", justify="right")
    table.add_column("Wall (s)", justify="right")
    table.add_column("Aggregate q/s", justify="right")
    table.add_column("q/s vs. C=1", justify="right")

    baselines: dict[str, float] = {}
    for r in results:
        if r.concurrency == min(rr.concurrency for rr in results if rr.db == r.db):
            n = len(r.latencies_ms)
            baselines[r.db] = n / r.wall_s if r.wall_s > 0 else float("nan")

    prev_db = None
    for r in results:
        lat = pd.Series(r.latencies_ms) / 1000.0
        n = len(r.latencies_ms)
        agg_qps = n / r.wall_s if r.wall_s > 0 else float("nan")
        scale_factor = agg_qps / baselines[r.db] if baselines.get(r.db) else float("nan")
        db_label = r.db if r.db != prev_db else ""
        table.add_row(
            db_label, str(r.concurrency), str(n),
            f"{lat.mean():.2f}", f"{lat.quantile(0.99):.2f}",
            f"{r.wall_s:.1f}", f"{agg_qps:.2f}", f"{scale_factor:.2f}x",
        )
        prev_db = r.db
    console.print(table)
    console.print(
        "\n[dim]'q/s vs. C=1' = aggregate throughput at this concurrency level, "
        "relative to the single-query baseline. Above 1.0x means more concurrent "
        "queries yield more total work done per second (the engine is exploiting "
        "extra cores); at/below 1.0x means concurrent queries are purely "
        "competing for the same execution resource (no effective parallelism "
        "gain -- and per-query latency simply rises with the crowd).[/dim]"
    )


# ---------------------------------------------------------------------------
# Scenario B — in-memory working-set convergence
# ---------------------------------------------------------------------------
#
# Run the SAME heavy_query() WARMUP_ROUNDS times in a row, single-threaded,
# and record each round's latency. The first round is "cold" (working set not
# resident anywhere relevant); later rounds should benefit from whatever
# in-memory structures / caches the engine maintains. We report the full
# sequence so the convergence curve itself is visible (not just first vs.
# last), plus the cold->hot ratio and the hot-state floor.

ConvergenceResult = namedtuple("ConvergenceResult", ["db", "round_latencies_ms"])


def run_warmup_convergence(runner: StrengthsRunner, rounds: int) -> ConvergenceResult:
    latencies = [runner.heavy_query() for _ in range(rounds)]
    return ConvergenceResult(runner.db_name, latencies)


def print_convergence_table(results: list[ConvergenceResult]) -> None:
    table = Table(
        title="Scenario B -- In-Memory Working-Set Convergence (same query, repeated back-to-back)",
        box=box.ROUNDED,
    )
    table.add_column("DB", style="bold")
    table.add_column("Round 1 'cold' (s)", justify="right")
    table.add_column("Best 'hot' (s)", justify="right")
    table.add_column("Last round (s)", justify="right")
    table.add_column("Cold -> hot speedup", justify="right")
    table.add_column("Per-round latencies (s)")

    for r in results:
        lat = [x / 1000.0 for x in r.round_latencies_ms]
        cold = lat[0]
        hot = min(lat[1:]) if len(lat) > 1 else lat[0]
        last = lat[-1]
        speedup = cold / hot if hot > 0 else float("nan")
        seq = " -> ".join(f"{x:.2f}" for x in lat)
        table.add_row(r.db, f"{cold:.2f}", f"{hot:.2f}", f"{last:.2f}", f"{speedup:.2f}x", seq)
    console.print(table)
    console.print(
        "\n[dim]'Cold -> hot speedup' = round-1 latency / fastest later round. A "
        "large speedup that holds steady across rounds shows the engine is "
        "successfully keeping the working set resident in memory and serving "
        "repeat queries from it; a small or unstable speedup suggests the "
        "engine isn't benefiting much from repetition at this data size (either "
        "because its caching is weak, or the working set still doesn't fit).[/dim]"
    )


# ---------------------------------------------------------------------------
# Scenario C — long transaction vs. chunked commits
# ---------------------------------------------------------------------------
#
# Insert LONGTXN_ROWS fresh rows two ways, sequentially (to avoid the two
# approaches competing for resources and confounding the comparison):
#   (a) "long"    -- ONE transaction/request that holds all rows uncommitted
#                    until the very end
#   (b) "chunked" -- many transactions, committing every LONGTXN_CHUNK_SIZE
#                    rows
#
# All inserted rows carry a unique, run-specific message_text prefix so they
# can be cleanly deleted afterwards (cleanup_inserted), leaving the table at
# its original 10M-row state for repeatable runs.
#
# What "handles long transactions well" looks like: the long-transaction
# throughput (rows/sec) is close to, or better than, the chunked approach's
# throughput -- because the engine doesn't need to pay redundant per-commit
# overhead, and its concurrency-control mechanism doesn't degrade with
# transaction duration/size. What "long transactions are costly" looks like:
# the long transaction is dramatically slower than chunked (or fails/times
# out outright) because the engine accumulates locks, MVCC bloat, undo/redo
# log pressure, or similar costs proportional to transaction duration.

LongTxnResult = namedtuple("LongTxnResult", ["db", "mode", "rows", "elapsed_ms", "error"])


def run_long_vs_chunked(runner: StrengthsRunner, n_rows: int, chunk_size: int, run_tag: str) -> list[LongTxnResult]:
    results = []
    for mode, cs in (("long (single transaction)", None), (f"chunked (commit every {chunk_size:,})", chunk_size)):
        prefix = f"sb-{run_tag}-{mode[:1]}-"
        rows = [_make_record() for _ in range(n_rows)]
        for r in rows:
            r["message_text"] = prefix + r["message_text"]
        try:
            elapsed_ms = runner.insert_rows(rows, cs)
            results.append(LongTxnResult(runner.db_name, mode, n_rows, elapsed_ms, None))
        except Exception as exc:
            results.append(LongTxnResult(runner.db_name, mode, n_rows, float("nan"), str(exc)[:200]))
        finally:
            try:
                runner.cleanup_inserted(prefix)
            except Exception as exc:
                console.print(f"  [yellow]warning:[/yellow] cleanup for prefix {prefix!r} failed: {exc}")
    return results


def print_long_vs_chunked_table(results: list[LongTxnResult]) -> None:
    table = Table(
        title="Scenario C -- Long Transaction vs. Chunked Commits (inserting the same N fresh rows two ways)",
        box=box.ROUNDED,
    )
    table.add_column("DB", style="bold")
    table.add_column("Mode")
    table.add_column("Rows", justify="right")
    table.add_column("Elapsed (s)", justify="right")
    table.add_column("Rows/sec", justify="right")
    table.add_column("Long vs. chunked", justify="right")
    table.add_column("Error")

    by_db: dict[str, dict[str, LongTxnResult]] = {}
    for r in results:
        by_db.setdefault(r.db, {})[r.mode] = r

    prev_db = None
    for db, modes in by_db.items():
        chunked_key = next((m for m in modes if m.startswith("chunked")), None)
        chunked_rps = None
        if chunked_key and not modes[chunked_key].error:
            cr = modes[chunked_key]
            chunked_rps = cr.rows / (cr.elapsed_ms / 1000.0)
        for mode, r in modes.items():
            db_label = db if db != prev_db else ""
            prev_db = db
            if r.error:
                table.add_row(db_label, mode, f"{r.rows:,}", "—", "—", "—", f"[red]{r.error}[/red]")
                continue
            secs = r.elapsed_ms / 1000.0
            rps = r.rows / secs if secs > 0 else float("nan")
            ratio = ""
            if mode.startswith("long") and chunked_rps:
                ratio = f"{rps / chunked_rps:.2f}x"
            table.add_row(db_label, mode, f"{r.rows:,}", f"{secs:.1f}", f"{rps:,.0f}", ratio, "")
    console.print(table)
    console.print(
        "\n[dim]'Long vs. chunked' = (rows/sec as one long transaction) / (rows/sec "
        "with periodic commits), for the same engine. Close to or above 1.0x means "
        "the engine truly handles long transactions well -- it doesn't need to "
        "break work into small commits to perform. Well below 1.0x (or an outright "
        "error/timeout) means long transactions carry a real architectural "
        "penalty for that engine.[/dim]"
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--only", choices=["a", "b", "c"], default=None,
        help="run a single scenario (a=parallel scan scaling, b=in-memory convergence, c=long-txn vs chunked)",
    )
    args = parser.parse_args()

    run_tag = uuid.uuid4().hex[:8]
    runners = [PostgresStrengthsRunner(), ElasticsearchStrengthsRunner(), TsurugiStrengthsRunner()]

    if args.only in (None, "a"):
        console.rule("[bold]Scenario A -- Parallel Scan Scaling (\"many-core\")[/bold]")
        console.print(
            f"[dim]Run the same heavy aggregation (COUNT/AVG/MIN/MAX over ~99% of "
            f"a 10M-row table) at increasing concurrency levels {SCAN_CONCURRENCIES}, "
            f"{SCAN_REPEATS_PER_LEVEL} queries per worker per level, and measure "
            "AGGREGATE throughput. This isolates whether more simultaneous queries "
            "translate into more total work done per second (real multi-core "
            "exploitation) or just longer queues (one shared bottleneck).[/dim]\n"
        )
        scan_results: list[ScanLevelResult] = []
        for runner in runners:
            console.print(f"[bold]{runner.db_name}[/bold]")
            for c in SCAN_CONCURRENCIES:
                console.print(f"  concurrency={c} ({c * SCAN_REPEATS_PER_LEVEL} queries)…", end=" ")
                level = run_scan_scaling(runner, [c], SCAN_REPEATS_PER_LEVEL)[0]
                scan_results.append(level)
                n = len(level.latencies_ms)
                console.print(
                    f"done ({n / level.wall_s:.2f} q/s aggregate, "
                    f"avg latency {sum(level.latencies_ms)/n/1000:.2f}s)"
                )
            console.print()
        print_scan_scaling_table(scan_results)
        console.print()

    if args.only in (None, "b"):
        console.rule("[bold]Scenario B -- In-Memory Working-Set Convergence[/bold]")
        console.print(
            f"[dim]Run the same heavy aggregation {WARMUP_ROUNDS} times back-to-back, "
            "single-threaded, and watch how latency evolves from 'cold' (round 1) "
            "toward a steady 'hot' state. This isolates the in-memory/caching "
            "story from the concurrency story in Scenario A.[/dim]\n"
        )
        conv_results: list[ConvergenceResult] = []
        for runner in runners:
            console.print(f"[bold]{runner.db_name}[/bold] -- running {WARMUP_ROUNDS} rounds…", end=" ")
            cr = run_warmup_convergence(runner, WARMUP_ROUNDS)
            conv_results.append(cr)
            lat = [x / 1000.0 for x in cr.round_latencies_ms]
            console.print(f"done (round 1: {lat[0]:.2f}s, last: {lat[-1]:.2f}s)")
        console.print()
        print_convergence_table(conv_results)
        console.print()

    if args.only in (None, "c"):
        console.rule("[bold]Scenario C -- Long Transaction vs. Chunked Commits (\"long transactions\")[/bold]")
        console.print(
            f"[dim]Insert {LONGTXN_ROWS:,} fresh rows two ways: as ONE long-running "
            f"transaction vs. many small transactions committing every "
            f"{LONGTXN_CHUNK_SIZE:,} rows. All inserted rows are deleted immediately "
            "after each measurement (tagged with a unique run prefix), so the table "
            "returns to its original state. This isolates whether an engine pays a "
            "structural penalty for holding a transaction open across a large "
            "amount of work.[/dim]\n"
        )
        longtxn_results: list[LongTxnResult] = []
        for runner in runners:
            console.print(f"[bold]{runner.db_name}[/bold]")
            before = runner.row_count()
            for r in run_long_vs_chunked(runner, LONGTXN_ROWS, LONGTXN_CHUNK_SIZE, run_tag):
                longtxn_results.append(r)
                if r.error:
                    console.print(f"  {r.mode}: [red]failed -- {r.error}[/red]")
                else:
                    secs = r.elapsed_ms / 1000.0
                    console.print(f"  {r.mode}: done in {secs:.1f}s ({r.rows / secs:,.0f} rows/sec)")
            after = runner.row_count()
            if after != before:
                console.print(
                    f"  [yellow]warning:[/yellow] row count changed from {before:,} to "
                    f"{after:,} -- cleanup may be incomplete; investigate before re-running."
                )
            console.print()
        print_long_vs_chunked_table(longtxn_results)


if __name__ == "__main__":
    main()
