"""
Tsurugi Strength Showcase — three targeted scenarios where Tsurugi's S-OCC
architecture should outperform PostgreSQL.

Each scenario prints a framed header explaining the design claim and expected
winner, runs both databases, then prints a verdict with the performance gap.

Academic basis:
  - Shirakami paper (arXiv 2303.18142): 19.7x lower latency than PostgreSQL
    on phone-billing hotspot workloads, 5.6x on bill-of-materials.
  - Tsurugi design docs: "lock-free, many-core, in-memory, long transactions"

Scenarios:
  1. Hotspot contention  — 20 accounts, 50 workers, 100 committed transfers each
  2. Many-core scan scaling — aggregation at concurrency 1, 4, 8, 12
  3. Long-txn vs chunked   — 300k row insert as one txn vs chunked 2k

Run:
    uv run python benchmark_showcase.py
    uv run python benchmark_showcase.py --only 1   # just contention
    uv run python benchmark_showcase.py --only 2   # just scan scaling
    uv run python benchmark_showcase.py --only 3   # just long-txn
"""
import argparse
import gc
import random
import threading
import time
import uuid
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import psycopg2
import psycopg2.errors
import tsurugi_dbapi as tsurugi
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich import box

from lib.db_utils import make_pg_connection, make_connection
from lib.metrics import (
    SystemMonitor, DBMetrics,
    collect_pg_metrics, collect_tsurugi_metrics,
    print_metrics_panel,
)
from benchmark_contention import (
    ACCOUNTS, STARTING_BALANCE, CONTENTION_WORKERS, CONTENTION_ITERATIONS, MAX_RETRIES,
    setup_postgres, setup_tsurugi,
    PostgresContentionRunner, TsurugiContentionRunner,
    run_contention_benchmark, TxnOutcome,
)
from benchmark_strengths import (
    SCAN_CONCURRENCIES, SCAN_REPEATS_PER_LEVEL, LONGTXN_ROWS, LONGTXN_CHUNK_SIZE,
    PostgresStrengthsRunner, TsurugiStrengthsRunner,
    run_scan_scaling, run_long_vs_chunked,
)

console = Console()


# ---------------------------------------------------------------------------
# Scenario header / verdict helpers
# ---------------------------------------------------------------------------

def _print_scenario_header(
    number: int,
    title: str,
    claim: str,
    expected: str,
    basis: str,
) -> None:
    body = (
        f"[bold]Design claim:[/bold]  {claim}\n"
        f"[bold]Expected winner:[/bold] {expected}\n"
        f"[bold]Academic basis:[/bold] {basis}"
    )
    console.print(Panel(body, title=f"[bold cyan]Scenario {number}: {title}[/bold cyan]",
                        border_style="cyan", expand=False, padding=(0, 2)))
    console.print()


def _print_verdict(scenario: str, tsurugi_val: float, pg_val: float,
                   metric: str, higher_is_better: bool = True) -> None:
    if higher_is_better:
        ratio = tsurugi_val / pg_val if pg_val > 0 else float("inf")
        tsurugi_wins = tsurugi_val > pg_val * 1.05
    else:
        ratio = pg_val / tsurugi_val if tsurugi_val > 0 else float("inf")
        tsurugi_wins = pg_val > tsurugi_val * 1.05

    if tsurugi_wins:
        msg = (
            f"[bold green]Tsurugi won[/bold green] — "
            f"{ratio:.2f}x better {metric} "
            f"(Tsurugi: {tsurugi_val:,.1f}, PostgreSQL: {pg_val:,.1f})"
        )
    else:
        msg = (
            f"[bold yellow]Tsurugi lost[/bold yellow] — "
            f"PostgreSQL {ratio:.2f}x better {metric} "
            f"(Tsurugi: {tsurugi_val:,.1f}, PostgreSQL: {pg_val:,.1f}). "
            "Further tuning or IPC transport may improve this result."
        )
    console.print(Panel(f"[bold]Verdict:[/bold] {msg}",
                        title=f"[dim]{scenario}[/dim]",
                        border_style="green" if tsurugi_wins else "yellow",
                        expand=False, padding=(0, 2)))
    console.print()
    return tsurugi_wins, ratio


# ---------------------------------------------------------------------------
# Scenario 1 — Hotspot contention
# ---------------------------------------------------------------------------

def run_scenario_1() -> tuple[bool, float]:
    _print_scenario_header(
        1,
        "Hotspot Contention (S-OCC vs SERIALIZABLE 2PL)",
        "S-OCC validates transactions at commit time — no lock queues, readers never\n"
        "  block writers, writers never block readers. Under high contention on a small\n"
        "  row set, OCC conflict detection is cheaper than lock-queue management.",
        "Tsurugi (OCC) — avoids lock escalation; conflicts are retried, not queued.",
        "Shirakami paper arXiv:2303.18142 — 19.7x lower latency than PostgreSQL\n"
        "  on phone-billing workload (20 accounts, 1000 concurrent workers).",
    )

    results = {}
    for runner_cls, setup_fn, db_name in (
        (PostgresContentionRunner, setup_postgres, "PostgreSQL"),
        (TsurugiContentionRunner, setup_tsurugi, "Tsurugi"),
    ):
        runner = runner_cls()
        console.print(f"[bold]{db_name}[/bold] — setting up {ACCOUNTS} accounts…", end=" ")
        setup_fn(runner.get_conn())
        console.print("done.")

        monitor = SystemMonitor()
        monitor.start()

        outcomes, errors, wall_clock = run_contention_benchmark(
            runner, CONTENTION_WORKERS, CONTENTION_ITERATIONS
        )

        snaps = monitor.stop()
        sys_summary = monitor.summary(snaps)

        committed = len(outcomes)
        qps = committed / wall_clock if wall_clock > 0 else 0.0
        latencies = [o.committed_ms for o in outcomes]

        total_retries = sum(o.retries for o in outcomes)
        console.print(
            f"  {committed:,} committed in {wall_clock:.1f}s — "
            f"{qps:,.1f} TPS, {total_retries:,} total retries, "
            f"{len(errors)} errors"
        )

        db_m = collect_pg_metrics(runner.get_conn()) if db_name == "PostgreSQL" else collect_tsurugi_metrics()
        print_metrics_panel(db_name, sys_summary, db_m, qps, latencies, len(errors),
                            committed + len(errors))

        results[db_name] = qps
        runner.teardown()
        gc.collect()
        console.print(f"[dim]── {db_name} unloaded from memory ──[/dim]\n")

    return _print_verdict("Scenario 1: Hotspot Contention",
                          results.get("Tsurugi", 0), results.get("PostgreSQL", 0),
                          "TPS", higher_is_better=True)


# ---------------------------------------------------------------------------
# Scenario 2 — Many-core scan scaling
# ---------------------------------------------------------------------------

def run_scenario_2() -> tuple[bool, float]:
    _print_scenario_header(
        2,
        "Many-Core Parallel Scan Scaling",
        "Tsurugi is designed for modern many-core hardware. When multiple threads\n"
        "  issue the same heavy aggregation concurrently, aggregate throughput should\n"
        "  scale with core count — unlike lock-based engines where concurrent queries\n"
        "  queue on a shared executor, keeping throughput flat.",
        "Tsurugi — aggregate q/s should scale ~linearly with concurrency; PG plateaus.",
        "Tsurugi design goals: 'hundreds of cores and massive memory'. Shirakami S-LTX\n"
        "  for batch jobs allows concurrent S-OCC short reads without blocking.",
    )

    results = {}
    for runner_cls, db_name in (
        (PostgresStrengthsRunner, "PostgreSQL"),
        (TsurugiStrengthsRunner, "Tsurugi"),
    ):
        runner = runner_cls()
        console.print(f"[bold]{db_name}[/bold]")

        monitor = SystemMonitor()
        monitor.start()

        scan_results = []
        for c in SCAN_CONCURRENCIES:
            console.print(f"  concurrency={c} ({c * SCAN_REPEATS_PER_LEVEL} queries)…", end=" ")
            level = run_scan_scaling(runner, [c], SCAN_REPEATS_PER_LEVEL)[0]
            scan_results.append(level)
            n = len(level.latencies_ms)
            console.print(f"done ({n / level.wall_s:.2f} q/s)")

        snaps = monitor.stop()
        sys_summary = monitor.summary(snaps)

        # Scaling factor: q/s at max concurrency vs q/s at concurrency=1
        c1_result = next(r for r in scan_results if r.concurrency == SCAN_CONCURRENCIES[0])
        cmax_result = next(r for r in scan_results if r.concurrency == SCAN_CONCURRENCIES[-1])
        c1_qps = len(c1_result.latencies_ms) / c1_result.wall_s
        cmax_qps = len(cmax_result.latencies_ms) / cmax_result.wall_s
        scale_factor = cmax_qps / c1_qps if c1_qps > 0 else 0.0

        all_latencies = [lat for r in scan_results for lat in r.latencies_ms]
        total_queries = sum(len(r.latencies_ms) for r in scan_results)
        total_wall = sum(r.wall_s for r in scan_results)
        avg_qps = total_queries / total_wall if total_wall > 0 else 0.0

        console.print(f"  Scaling factor (C={SCAN_CONCURRENCIES[-1]} vs C={SCAN_CONCURRENCIES[0]}): {scale_factor:.2f}x")

        db_m = collect_pg_metrics(runner.get_conn()) if db_name == "PostgreSQL" else collect_tsurugi_metrics()
        print_metrics_panel(db_name, sys_summary, db_m, avg_qps, all_latencies, 0, total_queries)

        results[db_name] = scale_factor
        runner.teardown()
        gc.collect()
        console.print(f"[dim]── {db_name} unloaded from memory ──[/dim]\n")

    return _print_verdict("Scenario 2: Many-Core Scan Scaling",
                          results.get("Tsurugi", 0), results.get("PostgreSQL", 0),
                          "scaling factor", higher_is_better=True)


# ---------------------------------------------------------------------------
# Scenario 3 — Long transaction vs chunked commits
# ---------------------------------------------------------------------------

def run_scenario_3() -> tuple[bool, float]:
    _print_scenario_header(
        3,
        "Long Transaction vs Chunked Commits",
        "Tsurugi's S-LTX (long transaction) mode is designed to handle large,\n"
        "  long-running transactions without WAL bloat, lock escalation, or MVCC\n"
        "  vacuum pressure. A single-commit insert of 300k rows should approach\n"
        "  or match the throughput of the same data loaded in 2k-row chunks.",
        "Tsurugi — long-txn rows/sec ≥ 80% of chunked rows/sec (PG typically ~40–60%).",
        "Shirakami paper: 680x throughput gain for S-LTX vs pure S-OCC on long-running\n"
        "  batch jobs. PG WAL overhead grows with open transaction duration.",
    )

    run_tag = uuid.uuid4().hex[:8]
    results: dict[str, dict[str, float]] = {}

    for runner_cls, db_name in (
        (PostgresStrengthsRunner, "PostgreSQL"),
        (TsurugiStrengthsRunner, "Tsurugi"),
    ):
        runner = runner_cls()
        console.print(f"[bold]{db_name}[/bold]")
        before = runner.row_count()

        monitor = SystemMonitor()
        monitor.start()

        txn_results = run_long_vs_chunked(runner, LONGTXN_ROWS, LONGTXN_CHUNK_SIZE, run_tag)

        snaps = monitor.stop()
        sys_summary = monitor.summary(snaps)

        rps_by_mode: dict[str, float] = {}
        for r in txn_results:
            if r.error:
                console.print(f"  {r.mode}: [red]failed — {r.error}[/red]")
                rps_by_mode[r.mode] = 0.0
            else:
                secs = r.elapsed_ms / 1000.0
                rps = r.rows / secs if secs > 0 else 0.0
                rps_by_mode[r.mode] = rps
                console.print(f"  {r.mode}: {secs:.1f}s ({rps:,.0f} rows/sec)")

        after = runner.row_count()
        if after != before:
            console.print(f"  [yellow]warning:[/yellow] row count {before:,} → {after:,}, cleanup may be incomplete.")

        all_latencies: list[float] = []
        total_rows = sum(r.rows for r in txn_results if not r.error)
        total_elapsed_s = sum(r.elapsed_ms / 1000.0 for r in txn_results if not r.error)
        avg_rps = total_rows / total_elapsed_s if total_elapsed_s > 0 else 0.0
        errors = sum(1 for r in txn_results if r.error)

        db_m = collect_pg_metrics(runner.get_conn()) if db_name == "PostgreSQL" else collect_tsurugi_metrics()
        print_metrics_panel(db_name, sys_summary, db_m, avg_rps, all_latencies, errors,
                            len(txn_results))

        # Key metric: ratio of long-txn rps to chunked rps for this engine
        chunked_key = next((k for k in rps_by_mode if k.startswith("chunked")), None)
        long_key = next((k for k in rps_by_mode if k.startswith("long")), None)
        if chunked_key and long_key and rps_by_mode[chunked_key] > 0:
            ratio = rps_by_mode[long_key] / rps_by_mode[chunked_key]
        else:
            ratio = 0.0
        results[db_name] = {"ratio": ratio, "long_rps": rps_by_mode.get(long_key or "", 0.0)}

        runner.teardown()
        gc.collect()
        console.print(f"[dim]── {db_name} unloaded from memory ──[/dim]\n")

    t_ratio = results.get("Tsurugi", {}).get("ratio", 0.0)
    p_ratio = results.get("PostgreSQL", {}).get("ratio", 0.0)
    return _print_verdict("Scenario 3: Long-Txn vs Chunked",
                          t_ratio, p_ratio,
                          "long-txn/chunked ratio", higher_is_better=True)


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

def _print_summary(scenario_wins: list[tuple[bool, float]], labels: list[str]) -> None:
    wins = sum(1 for w, _ in scenario_wins if w)
    table = Table(title="[bold]Tsurugi Strength Showcase — Summary[/bold]", box=box.ROUNDED)
    table.add_column("Scenario")
    table.add_column("Verdict", justify="center")
    table.add_column("Margin", justify="right")

    for (won, ratio), label in zip(scenario_wins, labels):
        verdict = "[green]Won[/green]" if won else "[yellow]Lost[/yellow]"
        table.add_row(label, verdict, f"{ratio:.2f}x")

    console.print(table)
    console.print(
        f"\n[bold]Tsurugi won {wins} of {len(scenario_wins)} scenarios.[/bold]\n"
        "[dim]Tsurugi benchmarks run over TCP (the primary production transport).\n"
        "For IPC performance (4× lower latency on local connections), refer to the Tsurugi documentation.[/dim]\n"
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=["1", "2", "3"], default=None,
                        help="run a single scenario")
    args = parser.parse_args()

    console.print(Panel(
        "[bold]Tsurugi Strength Showcase[/bold]\n\n"
        "These three scenarios target workloads where Tsurugi's S-OCC architecture\n"
        "has documented advantages over lock-based OLTP engines.\n"
        "Each scenario prints a framed claim, runs both databases sequentially\n"
        "(fully isolated between runs), then announces the winner.",
        border_style="bold blue",
        expand=False,
        padding=(1, 4),
    ))
    console.print()

    scenario_wins: list[tuple[bool, float]] = []
    labels = [
        "1. Hotspot Contention (TPS)",
        "2. Many-Core Scan Scaling",
        "3. Long-Txn vs Chunked",
    ]

    if args.only in (None, "1"):
        console.rule("[bold cyan]Scenario 1 — Hotspot Contention[/bold cyan]")
        scenario_wins.append(run_scenario_1())

    if args.only in (None, "2"):
        console.rule("[bold cyan]Scenario 2 — Many-Core Scan Scaling[/bold cyan]")
        scenario_wins.append(run_scenario_2())

    if args.only in (None, "3"):
        console.rule("[bold cyan]Scenario 3 — Long Transaction vs Chunked Commits[/bold cyan]")
        scenario_wins.append(run_scenario_3())

    if args.only is None:
        active_labels = labels
    else:
        active_labels = [labels[int(args.only) - 1]]

    if len(scenario_wins) > 1:
        console.rule("[bold]Final Summary[/bold]")
        _print_summary(scenario_wins, active_labels)


if __name__ == "__main__":
    main()
