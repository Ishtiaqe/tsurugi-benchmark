"""
Interactive benchmark runner — terminal menu for running each benchmark
against each database individually, with full resource metrics per run.

Features:
  - Auto Docker management: starts only the container(s) the selected test
    needs and stops the rest (frees RAM). In "All databases" mode it runs one
    engine at a time — start → test → stop → next — so only one DB is resident.
  - Selectable test size (quick / standard / full) so runs don't take forever.
  - Live progress bars / spinners so you can see what's happening.
  - Full resource metrics panel after every run.

Usage:
    uv run python run_benchmarks.py

Tuning test size:
    Pick a size at startup (quick / standard / full), or override any individual
    parameter with an environment variable before launching, e.g.:
        ITERATIONS_PER_THREAD=10 READ_WORKERS=8 uv run python run_benchmarks.py
    Env vars always win over the chosen size profile. Disable Docker management
    with BENCH_AUTO_DOCKER=0 (then start containers yourself).
"""
import gc
import json
import os
import subprocess
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.progress import (
    Progress, SpinnerColumn, BarColumn, TextColumn,
    MofNCompleteColumn, TimeElapsedColumn, TimeRemainingColumn,
)
from rich import box

from lib.db_utils import make_pg_connection, make_es_client, make_connection
from lib.metrics import (
    SystemMonitor, DBMetrics,
    collect_pg_metrics, collect_es_metrics, collect_tsurugi_metrics,
    print_metrics_panel,
)
from lib import docker_utils
from benchmark_logger import BenchmarkLogger, BenchmarkResult

console = Console()

DATA_DIR = Path(__file__).parent / "data"
IDS_PATH = DATA_DIR / "loaded_ids.json"
KEYWORDS_PATH = DATA_DIR / "seed_keywords.json"
TSURUGI_RESULTS_PATH = Path(os.getenv(
    "TSURUGI_RESULTS_PATH",
    str(DATA_DIR / "tsurugi_ipc_results.json"),
))

RUST_BIN = Path(__file__).parent / "tsurugi_rust_bench" / "target" / "release" / "tsurugi_rust_bench"

AUTO_DOCKER = os.getenv("BENCH_AUTO_DOCKER", "1") != "0"
BENCHMARK_LOGGER = BenchmarkLogger()  # Global logger for this run

# ---------------------------------------------------------------------------
# Test size profiles
# ---------------------------------------------------------------------------
#
# Each profile is a set of knobs scaling how much work every benchmark does.
# "quick" is sized so a full OLTP read run finishes in well under a minute even
# against the 10M-row table; "full" reproduces the original heavyweight numbers.
# Any individual knob can be overridden by setting the matching environment
# variable before launch — env always wins (we use setdefault below).

SIZE_PROFILES = {
    "quick": dict(
        read_workers=8, read_iters=5, write_workers=8, write_iters=20,
        contention_workers=20, contention_iters=25,
        scan_concurrencies="1,4,8", scan_repeats=2, warmup_rounds=5,
        longtxn_rows=20_000, longtxn_chunk=2_000,
        scale_scan_samples=3, scale_online_workers=4,
        scale_online_duration=8, scale_batch_rows=50_000,
    ),
    "standard": dict(
        read_workers=12, read_iters=25, write_workers=12, write_iters=50,
        contention_workers=50, contention_iters=50,
        scan_concurrencies="1,4,8,12", scan_repeats=3, warmup_rounds=8,
        longtxn_rows=100_000, longtxn_chunk=2_000,
        scale_scan_samples=5, scale_online_workers=8,
        scale_online_duration=15, scale_batch_rows=100_000,
    ),
    "full": dict(
        read_workers=12, read_iters=100, write_workers=20, write_iters=50,
        contention_workers=50, contention_iters=100,
        scan_concurrencies="1,4,8,12", scan_repeats=3, warmup_rounds=8,
        longtxn_rows=300_000, longtxn_chunk=2_000,
        scale_scan_samples=10, scale_online_workers=8,
        scale_online_duration=30, scale_batch_rows=200_000,
    ),
}

# Maps profile knob -> environment variable read by the benchmark modules.
_ENV_FOR_KNOB = {
    "read_workers": "READ_WORKERS",
    "read_iters": "ITERATIONS_PER_THREAD",
    "write_workers": "WRITE_WORKERS",
    "write_iters": "WRITE_ITERATIONS",
    "contention_workers": "CONTENTION_WORKERS",
    "contention_iters": "CONTENTION_ITERATIONS",
    "scan_concurrencies": "STRENGTHS_SCAN_CONCURRENCIES",
    "scan_repeats": "STRENGTHS_SCAN_REPEATS",
    "warmup_rounds": "STRENGTHS_WARMUP_ROUNDS",
    "longtxn_rows": "STRENGTHS_LONGTXN_ROWS",
    "longtxn_chunk": "STRENGTHS_LONGTXN_CHUNK_SIZE",
    "scale_scan_samples": "SCALE_SCAN_SAMPLES",
    "scale_online_workers": "SCALE_ONLINE_WORKERS",
    "scale_online_duration": "SCALE_ONLINE_DURATION_S",
    "scale_batch_rows": "SCALE_BATCH_ROWS",
}

# Effective parameters for the session, populated by apply_size().
PARAMS: dict = {}


# ---------------------------------------------------------------------------
# RunResult — accumulates per-DB benchmark output for the comparison table
# ---------------------------------------------------------------------------

@dataclass
class RunResult:
    db_name: str
    benchmark: str                               # "oltp_read" | "oltp_write"
    operation_latencies: dict = field(default_factory=dict)  # op → [ms, ...]
    wall_clock_per_op: dict = field(default_factory=dict)    # op → seconds
    sys_summary: dict = field(default_factory=dict)
    db_metrics: object = None
    errors: int = 0
    total: int = 0


def apply_size(size_key: str) -> None:
    """Push a size profile into the environment (without clobbering explicit
    user overrides) and record the effective values in PARAMS."""
    profile = SIZE_PROFILES[size_key]
    for knob, value in profile.items():
        os.environ.setdefault(_ENV_FOR_KNOB[knob], str(value))

    PARAMS.clear()
    PARAMS.update(
        size=size_key,
        read_workers=int(os.environ["READ_WORKERS"]),
        read_iters=int(os.environ["ITERATIONS_PER_THREAD"]),
        write_workers=int(os.environ["WRITE_WORKERS"]),
        write_iters=int(os.environ["WRITE_ITERATIONS"]),
        contention_workers=int(os.environ["CONTENTION_WORKERS"]),
        contention_iters=int(os.environ["CONTENTION_ITERATIONS"]),
        scan_concurrencies=[int(x) for x in os.environ["STRENGTHS_SCAN_CONCURRENCIES"].split(",")],
        scan_repeats=int(os.environ["STRENGTHS_SCAN_REPEATS"]),
        warmup_rounds=int(os.environ["STRENGTHS_WARMUP_ROUNDS"]),
        longtxn_rows=int(os.environ["STRENGTHS_LONGTXN_ROWS"]),
        longtxn_chunk=int(os.environ["STRENGTHS_LONGTXN_CHUNK_SIZE"]),
        scale_scan_samples=int(os.environ["SCALE_SCAN_SAMPLES"]),
        scale_online_workers=int(os.environ["SCALE_ONLINE_WORKERS"]),
        scale_online_duration=float(os.environ["SCALE_ONLINE_DURATION_S"]),
        scale_batch_rows=int(os.environ["SCALE_BATCH_ROWS"]),
    )


# ---------------------------------------------------------------------------
# Database / benchmark definitions
# ---------------------------------------------------------------------------

DB_CHOICES = {
    "1": "PostgreSQL",
    "2": "Elasticsearch",
    "3": "Tsurugi",
    "0": "All",
}

BENCHMARK_NARRATIVES = {
    "1": (
        "General OLTP: point lookups (single-row by primary key), aggregations "
        "(SUM/COUNT over large row ranges), and full-text search. This tests "
        "raw B-tree / inverted-index lookup speed — the regime where mature "
        "storage engines' single-threaded speed dominates over concurrency models."
    ),
    "2": (
        "Write throughput: concurrent single-row inserts, one transaction per row. "
        "Tests commit throughput and WAL/write path overhead under concurrent writers."
    ),
    "3": (
        "Hotspot contention: many threads transfer amounts between a tiny shared "
        "account pool (20 rows). Every transaction reads and writes the same rows — "
        "maximum contention. OCC (Tsurugi) validates at commit time; "
        "2PL+SSI (PostgreSQL) acquires locks eagerly. "
        "Shirakami paper: 19.7x lower latency for Tsurugi on this workload."
    ),
    "4": (
        "Three targeted strength scenarios:\n"
        "  A) Parallel scan scaling — does aggregate q/s grow with concurrency?\n"
        "  B) In-memory convergence — how fast does latency drop as data warms up?\n"
        "  C) Long-txn vs chunked — does holding one giant transaction hurt throughput?"
    ),
    "5": (
        "Large-scale (10M row) scan + batch+online coexistence: "
        "measures whether a database can sustain low-latency point lookups "
        "while a concurrent bulk-insert batch job is running. "
        "Tsurugi's S-LTX mode is designed for exactly this — batch jobs run "
        "without starving online readers."
    ),
    "6": "See benchmark_showcase.py for full narrative. Launching showcase now.",
}


# ---------------------------------------------------------------------------
# Progress helpers
# ---------------------------------------------------------------------------

def _await_with_progress(futures, count_fn, total: int, description: str) -> None:
    """Poll a live counter and render a real progress bar until all futures are
    done. `count_fn()` must return how many items are complete so far."""
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TextColumn("•"),
        TimeElapsedColumn(),
        TextColumn("eta"),
        TimeRemainingColumn(),
        console=console,
        transient=False,
    ) as progress:
        task = progress.add_task(description, total=total)
        while not all(f.done() for f in futures):
            progress.update(task, completed=min(count_fn(), total))
            time.sleep(0.1)
        progress.update(task, completed=total)
    for f in futures:
        f.result()  # surface any worker exception


def _run_with_spinner(description: str, fn, *args, **kwargs):
    """Run a blocking callable in a helper thread while showing an elapsed-time
    spinner, so long imported routines don't look frozen."""
    with ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(fn, *args, **kwargs)
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            TextColumn("•"),
            TimeElapsedColumn(),
            console=console,
            transient=True,
        ) as progress:
            progress.add_task(description, total=None)
            while not fut.done():
                time.sleep(0.1)
        return fut.result()


# ---------------------------------------------------------------------------
# Teardown helpers
# ---------------------------------------------------------------------------

def _teardown_runner(runner) -> None:
    if hasattr(runner, "teardown"):
        runner.teardown()
    gc.collect()


def _separator(db_name: str) -> None:
    console.print(f"\n[dim]── {db_name} unloaded from memory ──[/dim]\n")


def _ensure_rust_bin() -> bool:
    if RUST_BIN.exists():
        return True
    console.print("[cyan]Building Tsurugi Rust harness (first run, ~30s)…[/cyan]")
    r = subprocess.run(
        ["cargo", "build", "--release"],
        cwd=RUST_BIN.parent.parent.parent,
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        console.print(f"[red]Rust build failed:[/red]\n{r.stderr[:600]}")
        return False
    console.print("[green]Rust harness built.[/green]")
    return True


# ---------------------------------------------------------------------------
# Benchmark 1 & 2: General OLTP / Write
# ---------------------------------------------------------------------------

def _run_oltp_tsurugi(mode: str) -> "RunResult | None":
    """Run the Tsurugi OLTP benchmark via the Rust/TCP harness subprocess."""
    from benchmark import load_tsurugi_results, print_results

    if not _ensure_rust_bin():
        console.print("[red]Skipping Tsurugi — Rust build failed.[/red]")
        return None

    env = {
        **os.environ,
        "BENCHMARK_MODE":        mode,   # harness skips the phase it doesn't need
        "READ_WORKERS":          str(PARAMS["read_workers"]),
        "ITERATIONS_PER_THREAD": str(PARAMS["read_iters"]),
        "WRITE_WORKERS":         str(PARAMS["write_workers"]),
        "WRITE_ITERATIONS":      str(PARAMS["write_iters"]),
        "TSURUGI_RESULTS_PATH":  str(TSURUGI_RESULTS_PATH),
        "IDS_PATH":              str(IDS_PATH),
        "KEYWORDS_PATH":         str(KEYWORDS_PATH),
        "TS_BOUNDS_PATH":        str(DATA_DIR / "ts_bounds.json"),
    }

    rw, ri = PARAMS["read_workers"], PARAMS["read_iters"]
    ww, wi = PARAMS["write_workers"], PARAMS["write_iters"]

    monitor = SystemMonitor()
    monitor.start()

    proc = _run_with_spinner(
        f"[cyan]Tsurugi Rust bench ({rw}r×{ri}i  {ww}w×{wi}i)…",
        subprocess.run,
        [str(RUST_BIN)], env=env, capture_output=True, text=True,
    )

    snaps = monitor.stop()
    sys_summary = monitor.summary(snaps)

    if proc.returncode != 0:
        console.print(f"[red]Rust harness exited {proc.returncode}:[/red]")
        console.print(proc.stderr[:600] if proc.stderr else "(no stderr)")
        return None

    # Echo harness progress lines (eprintln! output) as dim text.
    for line in (proc.stderr or "").strip().splitlines():
        console.print(f"[dim]{line}[/dim]")

    all_results, wall_clock = load_tsurugi_results(TSURUGI_RESULTS_PATH)
    if not all_results:
        return None

    read_ops = {"point_lookup", "aggregation", "fts", "timeseries"}
    write_ops = {"insert"}
    keep = read_ops if mode == "read" else write_ops
    filtered = deque(r for r in all_results if r.operation in keep)
    filtered_wc = {k: v for k, v in wall_clock.items() if k[1] in keep}

    print_results(filtered, filtered_wc)

    try:
        post_m = collect_tsurugi_metrics()
    except Exception:
        post_m = DBMetrics()

    lat_list = [r.latency_ms for r in filtered]
    total_wall = sum(filtered_wc.values()) if filtered_wc else 1.0
    tps = len(lat_list) / total_wall if total_wall > 0 else 0.0
    print_metrics_panel("Tsurugi", sys_summary, post_m, tps, lat_list, 0, len(lat_list))
    _separator("Tsurugi")

    op_lats: dict = {}
    op_wall: dict = {}
    for r in filtered:
        op_lats.setdefault(r.operation, []).append(r.latency_ms)
    for (_, op), wc in filtered_wc.items():
        op_wall[op] = wc

    return RunResult(
        db_name="Tsurugi", benchmark=f"oltp_{mode}",
        operation_latencies=op_lats, wall_clock_per_op=op_wall,
        sys_summary=sys_summary, db_metrics=post_m,
        errors=0, total=len(lat_list),
    )


def _run_oltp_for_db(db_name: str, mode: str) -> "RunResult | None":
    from benchmark import (
        PostgresRunner, ElasticsearchRunner,
        run_worker, run_write_worker, print_results,
    )

    if db_name == "Tsurugi":
        return _run_oltp_tsurugi(mode)

    if db_name == "PostgreSQL":
        runner = PostgresRunner()
    elif db_name == "Elasticsearch":
        runner = ElasticsearchRunner()
    else:
        console.print(f"[red]Unknown DB: {db_name}[/red]")
        return None

    id_pool: list[str] = json.loads(IDS_PATH.read_text())
    keyword_pool: list[str] = json.loads(KEYWORDS_PATH.read_text())
    results: deque = deque()
    errors: list = []
    wall_clock: dict = {}

    monitor = SystemMonitor()
    monitor.start()

    if mode == "read":
        workers = PARAMS["read_workers"]
        iters = PARAMS["read_iters"]
        total = workers * iters * 4  # 4 ops per iteration

        with console.status(f"[cyan]Pre-warming {workers} connections…", spinner="dots"):
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for f in as_completed([pool.submit(runner.get_conn) for _ in range(workers)]):
                    f.exception()

        base = len(results) + len(errors)
        t_start = time.monotonic()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(run_worker, runner, id_pool, keyword_pool, results, errors, iters)
                for _ in range(workers)
            ]
            _await_with_progress(
                futs, lambda: len(results) + len(errors) - base, total,
                f"{db_name} read ({workers}w × {iters}i × 3 ops)",
            )
        wall_s = time.monotonic() - t_start
        for op in ("point_lookup", "aggregation", "fts", "timeseries"):
            wall_clock[(db_name, op)] = wall_s / 3

    else:  # write
        workers = PARAMS["write_workers"]
        iters = PARAMS["write_iters"]
        total = workers * iters

        with console.status(f"[cyan]Pre-warming {workers} connections…", spinner="dots"):
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for f in as_completed([pool.submit(runner.get_conn) for _ in range(workers)]):
                    f.exception()

        base = len(results) + len(errors)
        t_start = time.monotonic()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(run_write_worker, runner, results, errors, iters)
                for _ in range(workers)
            ]
            _await_with_progress(
                futs, lambda: len(results) + len(errors) - base, total,
                f"{db_name} write ({workers}w × {iters}i)",
            )
        wall_s = time.monotonic() - t_start
        wall_clock[(db_name, "insert")] = wall_s

    snaps = monitor.stop()
    sys_summary = monitor.summary(snaps)

    print_results(results, wall_clock)

    try:
        post_conn = make_pg_connection() if db_name == "PostgreSQL" else make_es_client()
        post_m = collect_pg_metrics(post_conn) if db_name == "PostgreSQL" else collect_es_metrics(post_conn)
    except Exception:
        post_m = DBMetrics()

    lat_list = [r.latency_ms for r in results]
    total_wall = sum(wall_clock.values()) if wall_clock else 1.0
    tps = len(lat_list) / total_wall if total_wall > 0 else 0.0
    print_metrics_panel(db_name, sys_summary, post_m, tps, lat_list, len(errors), len(lat_list) + len(errors))

    _teardown_runner(runner)
    _separator(db_name)

    op_lats: dict = {}
    op_wall: dict = {}
    for r in results:
        op_lats.setdefault(r.operation, []).append(r.latency_ms)
    for (_, op), wc in wall_clock.items():
        op_wall[op] = wc

    return RunResult(
        db_name=db_name, benchmark=f"oltp_{mode}",
        operation_latencies=op_lats, wall_clock_per_op=op_wall,
        sys_summary=sys_summary, db_metrics=post_m,
        errors=len(errors), total=len(lat_list) + len(errors),
    )


# ---------------------------------------------------------------------------
# Benchmark 3: Hotspot contention
# ---------------------------------------------------------------------------

def _run_contention_for_db(db_name: str) -> "RunResult | None":
    from benchmark_contention import (
        ACCOUNTS, STARTING_BALANCE,
        setup_postgres, setup_tsurugi,
        PostgresContentionRunner, TsurugiContentionRunner,
        run_contention_benchmark, print_contention_results,
    )

    if db_name not in ("PostgreSQL", "Tsurugi"):
        console.print(f"  [dim]Contention benchmark is PostgreSQL vs Tsurugi only — skipping {db_name}.[/dim]")
        return None

    runner_cls = PostgresContentionRunner if db_name == "PostgreSQL" else TsurugiContentionRunner
    setup_fn = setup_postgres if db_name == "PostgreSQL" else setup_tsurugi
    runner = runner_cls()

    workers = PARAMS["contention_workers"]
    iters = PARAMS["contention_iters"]

    with console.status(f"[cyan]Setting up {ACCOUNTS} accounts for {db_name}…", spinner="dots"):
        setup_fn(runner.get_conn())

    monitor = SystemMonitor()
    monitor.start()

    outcomes, errs, wall_clock = _run_with_spinner(
        f"{db_name} contention ({workers}w × {iters} transfers each)…",
        run_contention_benchmark, runner, workers, iters,
    )

    snaps = monitor.stop()
    sys_summary = monitor.summary(snaps)

    committed = len(outcomes)
    qps = committed / wall_clock if wall_clock > 0 else 0.0
    latencies = [o.committed_ms for o in outcomes]
    total_retries = sum(o.retries for o in outcomes)
    avg_retries = total_retries / committed if committed > 0 else 0.0

    expected_total = ACCOUNTS * STARTING_BALANCE
    final_total = runner.total_balance()
    conserved = final_total == expected_total

    console.print(
        f"  {committed:,} committed, {len(errs)} errors, "
        f"{total_retries:,} retries ({avg_retries:.2f}/txn), "
        f"conservation: {'[green]OK[/green]' if conserved else '[red]FAIL[/red]'}"
    )

    print_contention_results([{
        "db": db_name, "committed": committed, "errors": len(errs),
        "qps": qps, "latencies_ms": latencies, "avg_retries": avg_retries,
        "conserved": conserved,
    }])

    try:
        post_conn = make_pg_connection() if db_name == "PostgreSQL" else None
        post_m = collect_pg_metrics(post_conn) if post_conn else collect_tsurugi_metrics()
    except Exception:
        post_m = DBMetrics()

    print_metrics_panel(db_name, sys_summary, post_m, qps, latencies, len(errs), committed + len(errs))

    _teardown_runner(runner)
    _separator(db_name)

    op_lats = {"transfer": latencies}
    op_wall = {"transfer": wall_clock}

    return RunResult(
        db_name=db_name, benchmark="contention",
        operation_latencies=op_lats, wall_clock_per_op=op_wall,
        sys_summary=sys_summary, db_metrics=post_m,
        errors=len(errs), total=committed + len(errs),
    )


# ---------------------------------------------------------------------------
# Benchmark 4: Strengths (scan scaling / convergence / long-txn)
# ---------------------------------------------------------------------------

def _run_strengths_for_db(db_name: str) -> None:
    if db_name == "Elasticsearch":
        console.print(f"  [dim]Strengths benchmark runs PostgreSQL and Tsurugi only — skipping {db_name}.[/dim]")
        return

    from benchmark_strengths import (
        PostgresStrengthsRunner, TsurugiStrengthsRunner,
        run_scan_scaling, run_warmup_convergence, run_long_vs_chunked,
        print_scan_scaling_table, print_convergence_table, print_long_vs_chunked_table,
    )
    import uuid

    runner_cls = PostgresStrengthsRunner if db_name == "PostgreSQL" else TsurugiStrengthsRunner
    runner = runner_cls()

    if db_name in ("PostgreSQL", "Tsurugi"):
        from ingest import ensure_ingested
        ensure_ingested(db_name)

    concurrencies = PARAMS["scan_concurrencies"]
    repeats = PARAMS["scan_repeats"]
    rounds = PARAMS["warmup_rounds"]
    longtxn_rows = PARAMS["longtxn_rows"]
    longtxn_chunk = PARAMS["longtxn_chunk"]

    monitor = SystemMonitor()
    monitor.start()

    console.rule(f"[dim]{db_name} — Scenario A: Parallel Scan Scaling[/dim]")
    scan_results = []
    for c in concurrencies:
        level = _run_with_spinner(
            f"{db_name} scan @ concurrency {c} ({c * repeats} queries)…",
            lambda c=c: run_scan_scaling(runner, [c], repeats)[0],
        )
        scan_results.append(level)
        n = len(level.latencies_ms)
        console.print(f"  concurrency={c}: {n / level.wall_s:.2f} q/s aggregate")
    print_scan_scaling_table(scan_results)

    console.rule(f"[dim]{db_name} — Scenario B: In-Memory Convergence[/dim]")
    conv = _run_with_spinner(
        f"{db_name} warmup ({rounds} rounds)…",
        run_warmup_convergence, runner, rounds,
    )
    print_convergence_table([conv])

    console.rule(f"[dim]{db_name} — Scenario C: Long-Txn vs Chunked[/dim]")
    run_tag = uuid.uuid4().hex[:8]
    longtxn = _run_with_spinner(
        f"{db_name} long-txn vs chunked ({longtxn_rows:,} rows ×2)…",
        run_long_vs_chunked, runner, longtxn_rows, longtxn_chunk, run_tag,
    )
    print_long_vs_chunked_table(longtxn)

    snaps = monitor.stop()
    sys_summary = monitor.summary(snaps)

    flat_latencies = [lat for level in scan_results for lat in level.latencies_ms]
    total_wall = sum(level.wall_s for level in scan_results)
    avg_qps = sum(len(level.latencies_ms) for level in scan_results) / total_wall if total_wall > 0 else 0.0

    try:
        post_conn = make_pg_connection() if db_name == "PostgreSQL" else None
        post_m = collect_pg_metrics(post_conn) if post_conn else collect_tsurugi_metrics()
    except Exception:
        post_m = DBMetrics()

    print_metrics_panel(db_name, sys_summary, post_m, avg_qps, flat_latencies, 0, len(flat_latencies))

    _teardown_runner(runner)
    _separator(db_name)


# ---------------------------------------------------------------------------
# Benchmark 5: Large-scale
# ---------------------------------------------------------------------------

def _run_scale_for_db(db_name: str) -> None:
    from benchmark_scale import (
        PostgresScaleRunner, ElasticsearchScaleRunner, TsurugiScaleRunner,
        run_large_scan, measure_online_baseline, measure_online_under_batch,
        print_scan_table, print_coexistence_table,
    )

    runner_map = {
        "PostgreSQL": PostgresScaleRunner,
        "Elasticsearch": ElasticsearchScaleRunner,
        "Tsurugi": TsurugiScaleRunner,
    }
    runner_cls = runner_map.get(db_name)
    if not runner_cls:
        console.print(f"  [red]Unknown DB for scale benchmark: {db_name}[/red]")
        return

    runner = runner_cls()
    ids: list[str] = json.loads(IDS_PATH.read_text())
    samples = PARAMS["scale_scan_samples"]
    batch_rows = PARAMS["scale_batch_rows"]
    online_dur = PARAMS["scale_online_duration"]

    if db_name in ("PostgreSQL", "Tsurugi"):
        from ingest import ensure_ingested
        ensure_ingested(db_name)

    monitor = SystemMonitor()
    monitor.start()

    console.rule(f"[dim]{db_name} — Large Scan[/dim]")
    scan_latencies = _run_with_spinner(
        f"{db_name} large scan ({samples} samples over 10M rows)…",
        run_large_scan, runner, samples,
    )
    print_scan_table([{"db": db_name, "latencies_ms": scan_latencies}])

    console.rule(f"[dim]{db_name} — Online Baseline ({online_dur:.0f}s)[/dim]")
    baseline_lats = _run_with_spinner(
        f"{db_name} online baseline ({online_dur:.0f}s point lookups)…",
        measure_online_baseline, runner, ids,
    )

    console.rule(f"[dim]{db_name} — Batch + Online Coexistence[/dim]")
    loaded_lats, batch_elapsed, batch_err = _run_with_spinner(
        f"{db_name} online while batch-inserting {batch_rows:,} rows…",
        measure_online_under_batch, runner, ids, batch_rows,
    )
    if batch_err:
        console.print(f"  [yellow]Batch error:[/yellow] {batch_err}")

    print_coexistence_table([
        {"db": db_name, "phase": "baseline (no batch)", "latencies_ms": baseline_lats},
        {"db": db_name, "phase": "under concurrent batch", "latencies_ms": loaded_lats},
    ])

    snaps = monitor.stop()
    sys_summary = monitor.summary(snaps)

    try:
        post_conn = make_pg_connection() if db_name == "PostgreSQL" else (
            make_es_client() if db_name == "Elasticsearch" else None
        )
        post_m = (collect_pg_metrics(post_conn) if db_name == "PostgreSQL" else
                  collect_es_metrics(post_conn) if db_name == "Elasticsearch" else collect_tsurugi_metrics())
    except Exception:
        post_m = DBMetrics()

    all_lats = scan_latencies + baseline_lats + loaded_lats
    total_time = sum(scan_latencies) / 1000.0 + online_dur * 2
    avg_qps = len(all_lats) / total_time if total_time > 0 else 0.0
    print_metrics_panel(db_name, sys_summary, post_m, avg_qps, all_lats, 0, len(all_lats))

    _teardown_runner(runner)
    _separator(db_name)


# ---------------------------------------------------------------------------
# Comparison table — shown after "All databases" runs complete
# ---------------------------------------------------------------------------

def _print_comparison_table(results: list) -> None:
    """Render a side-by-side table for all DBs × all operations from RunResult list."""
    if not results:
        return

    benchmark = results[0].benchmark
    title = {
        "oltp_read":  "All Databases — OLTP Read Comparison",
        "oltp_write": "All Databases — OLTP Write Comparison",
        "contention": "All Databases — Contention Comparison",
    }.get(benchmark, f"All Databases — {benchmark.replace('_', ' ').title()} Comparison")

    # Dynamically extract all unique operations from results
    all_ops_set = set()
    for r in results:
        all_ops_set.update(r.operation_latencies.keys())

    # Order operations: OLTP ops first, then others
    op_order = ["point_lookup", "aggregation", "fts", "timeseries", "insert", "transfer"]
    all_ops = [op for op in op_order if op in all_ops_set]
    # Add any other operations not in the default order
    for op in sorted(all_ops_set):
        if op not in all_ops:
            all_ops.append(op)

    # Build metric dicts: {db: {op: {metric: value}}}
    metrics: dict = {}
    for r in results:
        metrics[r.db_name] = {}
        for op, lats in r.operation_latencies.items():
            if not lats:
                continue
            wall = r.wall_clock_per_op.get(op, 1.0)
            tps = len(lats) / wall if wall > 0 else 0.0
            sl = sorted(lats)
            n = len(sl)
            metrics[r.db_name][op] = {
                "count": n,
                "tps": tps,
                "avg": sum(lats) / n,
                "p50": sl[max(0, int(n * 0.50) - 1)],
                "p95": sl[max(0, int(n * 0.95) - 1)],
                "p99": sl[max(0, int(n * 0.99) - 1)],
            }

    # Determine winner per (op, metric)
    winners: dict = {}
    for op in all_ops:
        for metric in ("tps", "avg", "p50", "p95", "p99"):
            best_db, best_val = None, None
            for r in results:
                val = metrics.get(r.db_name, {}).get(op, {}).get(metric)
                if val is None:
                    continue
                if best_val is None or (metric == "tps" and val > best_val) or (metric != "tps" and val < best_val):
                    best_db, best_val = r.db_name, val
            if best_db:
                winners[(op, metric)] = best_db

    table = Table(title=title, box=box.ROUNDED, show_header=True, header_style="bold")
    table.add_column("DB",        style="white", min_width=14)
    table.add_column("Operation", style="white", min_width=13)
    table.add_column("Count",     justify="right", style="dim")
    table.add_column("TPS",       justify="right")
    table.add_column("Avg (ms)",  justify="right")
    table.add_column("P50 (ms)",  justify="right")
    table.add_column("P95 (ms)",  justify="right")
    table.add_column("P99 (ms)",  justify="right")
    table.add_column("CPU%",      justify="right", style="dim")
    table.add_column("Mem GB",    justify="right", style="dim")

    db_order = ["PostgreSQL", "Elasticsearch", "Tsurugi"]
    ordered = sorted(results, key=lambda r: db_order.index(r.db_name) if r.db_name in db_order else 99)

    for rr in ordered:
        db = rr.db_name
        cpu_str = f"{rr.sys_summary.get('avg_cpu_pct', 0):.0f}%"
        mem_gb = rr.sys_summary.get('avg_mem_gb', 0)
        mem_str = f"{mem_gb:.1f}" if mem_gb else "—"

        first = True
        for op in all_ops:
            od = metrics.get(db, {}).get(op)
            if od is None:
                continue

            def _cell(metric: str, fmt: str, od=od, op=op, db=db) -> str:
                val = od[metric]
                text = fmt.format(val)
                return f"[green]{text}[/green]" if winners.get((op, metric)) == db else text

            table.add_row(
                db if first else "",
                op,
                str(od["count"]),
                _cell("tps", "{:,.1f}"),
                _cell("avg", "{:.2f}"),
                _cell("p50", "{:.2f}"),
                _cell("p95", "{:.2f}"),
                _cell("p99", "{:.2f}"),
                cpu_str if first else "",
                mem_str if first else "",
            )
            first = False

    console.print()
    console.print(table)
    console.print("[dim]Green = best for that metric. TPS: higher is better; latency: lower is better.[/dim]")


# ---------------------------------------------------------------------------
# Benchmark 6: Tsurugi showcase
# ---------------------------------------------------------------------------

def _run_showcase() -> None:
    import subprocess
    if AUTO_DOCKER:
        # Showcase pits PostgreSQL against Tsurugi — keep both up, drop ES.
        docker_utils.ensure_only({"postgres", "tsurugi"})
    console.print("[dim]Launching benchmark_showcase.py…[/dim]")
    subprocess.run([sys.executable, "benchmark_showcase.py"], check=False)


# ---------------------------------------------------------------------------
# DB selection / docker resolution
# ---------------------------------------------------------------------------

def _resolve_dbs(choice: str, benchmark: str) -> list[str]:
    if choice == "0":
        if benchmark in ("3", "4"):
            return ["PostgreSQL", "Tsurugi"]
        return ["PostgreSQL", "Elasticsearch", "Tsurugi"]
    return [DB_CHOICES[choice]]


def _needed_service(db_name: str, _benchmark: str) -> str | None:
    """Which compose service must be live for this (db, benchmark) pair."""
    return docker_utils.SERVICE_BY_DB.get(db_name)


# ---------------------------------------------------------------------------
# Menu
# ---------------------------------------------------------------------------

def _print_menu() -> None:
    console.print(Panel(
        "[bold]Tsurugi Demo — Benchmark Runner[/bold]\n\n"
        "[bold]Select database:[/bold]\n"
        "  [cyan][1][/cyan] PostgreSQL\n"
        "  [cyan][2][/cyan] Elasticsearch\n"
        "  [cyan][3][/cyan] Tsurugi\n"
        "  [cyan][0][/cyan] All databases (one at a time — start, test, stop, next)\n"
        "  [cyan]s[/cyan] = Change test size      [cyan]q[/cyan] = Quit\n\n"
        "[bold]Select benchmark:[/bold]\n"
        "  [green][1][/green] General OLTP — point lookup / aggregation / FTS\n"
        "  [green][2][/green] Write throughput — concurrent inserts\n"
        "  [green][3][/green] Hotspot contention — OCC vs SERIALIZABLE 2PL  [yellow]← Tsurugi strength[/yellow]\n"
        "  [green][4][/green] Scan scaling / memory convergence / long-txn   [yellow]← Tsurugi strength[/yellow]\n"
        "  [green][5][/green] Large-scale scan + batch+online coexistence\n"
        "  [green][6][/green] Tsurugi strength showcase — narrative + verdicts",
        border_style="bold blue", expand=False, padding=(1, 3),
    ))
    _print_params_line()


def _print_params_line() -> None:
    p = PARAMS
    docker_state = "[green]on[/green]" if AUTO_DOCKER else "[yellow]off[/yellow]"
    console.print(
        f"[dim]Size: [bold]{p['size']}[/bold]  |  "
        f"OLTP read {p['read_workers']}w×{p['read_iters']}i  |  "
        f"write {p['write_workers']}w×{p['write_iters']}i  |  "
        f"contention {p['contention_workers']}w×{p['contention_iters']}  |  "
        f"long-txn {p['longtxn_rows']:,} rows  |  "
        f"batch {p['scale_batch_rows']:,} rows  |  "
        f"auto-docker {docker_state}[/dim]"
    )


def _print_size_table() -> None:
    table = Table(title="Test size profiles", box=box.ROUNDED)
    table.add_column("Knob", style="bold")
    for key in SIZE_PROFILES:
        style = "green" if key == PARAMS.get("size") else ""
        table.add_column(key, justify="right", style=style)
    rows = [
        ("OLTP read", "read_workers", "read_iters", lambda v: f"{v[0]}w × {v[1]}i × 3"),
        ("OLTP write", "write_workers", "write_iters", lambda v: f"{v[0]}w × {v[1]}i"),
        ("Contention", "contention_workers", "contention_iters", lambda v: f"{v[0]}w × {v[1]}"),
        ("Scan concurrencies", "scan_concurrencies", None, lambda v: str(v[0])),
        ("Warmup rounds", "warmup_rounds", None, lambda v: str(v[0])),
        ("Long-txn rows", "longtxn_rows", None, lambda v: f"{v[0]:,}"),
        ("Scale scan samples", "scale_scan_samples", None, lambda v: str(v[0])),
        ("Scale online (s)", "scale_online_duration", None, lambda v: str(v[0])),
        ("Scale batch rows", "scale_batch_rows", None, lambda v: f"{v[0]:,}"),
    ]
    for label, k1, k2, fmt in rows:
        cells = [label]
        for key in SIZE_PROFILES:
            prof = SIZE_PROFILES[key]
            vals = (prof[k1],) if k2 is None else (prof[k1], prof[k2])
            cells.append(fmt(vals))
        table.add_row(*cells)
    console.print(table)
    console.print(
        "[dim]Override any single knob with its env var before launch, e.g. "
        "[bold]ITERATIONS_PER_THREAD=10 uv run python run_benchmarks.py[/bold]. "
        "Env vars always win over the profile.[/dim]"
    )


def _prompt(prompt_str: str, valid: set[str]) -> str:
    while True:
        try:
            val = input(prompt_str).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "q"
        if val in valid:
            return val
        console.print(f"  [red]Invalid choice '{val}'. Enter one of: {', '.join(sorted(valid))}[/red]")


def _choose_size_interactive() -> str:
    console.print(Panel(
        "[bold]Choose a test size[/bold]\n\n"
        "  [cyan][1][/cyan] quick     — sub-minute runs, great for iterating / demos\n"
        "  [cyan][2][/cyan] standard  — moderate load, more stable numbers\n"
        "  [cyan][3][/cyan] full      — original heavyweight load (can take many minutes)",
        border_style="cyan", expand=False, padding=(1, 3),
    ))
    _print_size_table()
    choice = _prompt("\nSize [1=quick / 2=standard / 3=full]: ", {"1", "2", "3"})
    return {"1": "quick", "2": "standard", "3": "full"}[choice]


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main() -> None:
    for path in (IDS_PATH, KEYWORDS_PATH):
        if not path.exists():
            console.print(
                f"[red]Error:[/red] {path} not found. "
                "Run [bold]generate_data.py[/bold] then [bold]ingest.py[/bold] first."
            )
            sys.exit(1)

    global AUTO_DOCKER
    if AUTO_DOCKER and not docker_utils.docker_available():
        console.print(
            "[yellow]`docker compose` not available — auto Docker management disabled. "
            "Start containers manually.[/yellow]"
        )
        AUTO_DOCKER = False

    console.clear()
    size_key = os.getenv("BENCH_SIZE")
    if size_key not in SIZE_PROFILES:
        size_key = _choose_size_interactive()
    apply_size(size_key)

    while True:
        console.clear()
        _print_menu()

        db_choice = _prompt("\nDB [0/1/2/3 | s=size | q=quit]: ", {"0", "1", "2", "3", "s", "q"})
        if db_choice == "q":
            break
        if db_choice == "s":
            # Re-pick size. Clearing the env lets the new profile take effect.
            for env_name in _ENV_FOR_KNOB.values():
                os.environ.pop(env_name, None)
            apply_size(_choose_size_interactive())
            continue

        bench_choice = _prompt("Benchmark [1/2/3/4/5/6 | q=back]: ", {"1", "2", "3", "4", "5", "6", "q"})
        if bench_choice == "q":
            continue

        narrative = BENCHMARK_NARRATIVES.get(bench_choice, "")
        if narrative:
            console.print(Panel(narrative, title="[dim]What this tests[/dim]",
                                border_style="dim", expand=False, padding=(0, 2)))
            console.print()

        if bench_choice == "6":
            _run_showcase()
        else:
            dbs = _resolve_dbs(db_choice, bench_choice)
            run_results: list = []
            for db_name in dbs:
                console.rule(f"[bold]{db_name}[/bold]")

                if AUTO_DOCKER:
                    svc = _needed_service(db_name, bench_choice)
                    if svc:
                        # Stops the other engines (frees RAM), starts this one.
                        if not docker_utils.ensure_only({svc}):
                            console.print(f"[red]Could not start {svc}; skipping {db_name}.[/red]")
                            continue

                if bench_choice in ("1", "2"):
                    result = _run_oltp_for_db(db_name, {"1": "read", "2": "write"}[bench_choice])
                    if result:
                        run_results.append(result)
                elif bench_choice == "3":
                    result = _run_contention_for_db(db_name)
                    if result:
                        run_results.append(result)
                elif bench_choice == "4":
                    _run_strengths_for_db(db_name)
                elif bench_choice == "5":
                    _run_scale_for_db(db_name)

            if len(run_results) > 1:
                _print_comparison_table(run_results)

        input("\nPress Enter to return to menu…")

    # Exit: optionally free all DB memory.
    if AUTO_DOCKER:
        stop = _prompt("\nStop all database containers to free memory? [y/N]: ", {"y", "n", ""})
        if stop == "y":
            docker_utils.stop_all_dbs()

    # Save benchmark results if any were recorded
    if BENCHMARK_LOGGER.results:
        BENCHMARK_LOGGER.save()
        console.print("\n[dim]Benchmark results saved.[/dim]")

    console.print("[dim]Goodbye.[/dim]")


if __name__ == "__main__":
    main()
