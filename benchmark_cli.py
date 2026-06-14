#!/usr/bin/env python3
"""
CLI tool for benchmark result management and analysis.

Usage:
    python benchmark_cli.py list                    # List all saved runs
    python benchmark_cli.py show <run_id>           # Show details of a run
    python benchmark_cli.py compare <baseline> <current>  # Compare two runs
    python benchmark_cli.py latest                  # Show latest run
    python benchmark_cli.py trend <scenario> <db>   # Show trend over time
"""
import json
import sys
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.table import Table
from rich import box

from benchmark_logger import BenchmarkComparator, RESULTS_DIR

console = Console()


def list_runs():
    """List all saved benchmark runs."""
    runs = BenchmarkComparator.get_runs()
    if not runs:
        console.print("[yellow]No benchmark runs found.[/yellow]")
        return

    console.rule("[bold]Saved Benchmark Runs[/bold]")
    table = Table(box=box.ROUNDED)
    table.add_column("Run ID", style="cyan")
    table.add_column("Timestamp", style="yellow")
    table.add_column("Databases", style="green")
    table.add_column("Scenarios", style="magenta")

    for run_id in runs:
        try:
            run_data = BenchmarkComparator.load_run(run_id)
            timestamp = run_data.get("timestamp", "unknown")[:19]
            dbs = set(r["db"] for r in run_data["results"])
            scenarios = set(r["scenario"] for r in run_data["results"])

            table.add_row(
                run_id,
                timestamp,
                ", ".join(sorted(dbs)),
                ", ".join(sorted(scenarios)),
            )
        except Exception as e:
            table.add_row(run_id, "[red]Error[/red]", str(e))

    console.print(table)


def show_run(run_id: str):
    """Show details of a benchmark run."""
    try:
        run_data = BenchmarkComparator.load_run(run_id)
    except FileNotFoundError:
        console.print(f"[red]Run {run_id} not found.[/red]")
        return

    console.rule(f"[bold]Run: {run_id}[/bold]")

    # System info
    console.print("\n[bold]System Info[/bold]")
    system = run_data.get("system", {})
    if system:
        console.print(f"  CPUs: {system.get('cpu_count', 'unknown')}")
        memory_kb = system.get("memory_kb", 0)
        if memory_kb:
            console.print(f"  Memory: {memory_kb / 1024 / 1024:.1f} GB")

    # Database versions
    console.print("\n[bold]Database Versions[/bold]")
    for db, version in run_data.get("databases", {}).items():
        console.print(f"  {db}: {version}")

    # Results table
    console.print("\n[bold]Results[/bold]")
    table = Table(box=box.ROUNDED)
    table.add_column("Scenario", style="cyan")
    table.add_column("Database", style="cyan")
    table.add_column("Mean (ms)", style="yellow")
    table.add_column("Median (ms)", style="yellow")
    table.add_column("P95 (ms)", style="yellow")
    table.add_column("Samples", style="green")

    for result in sorted(run_data["results"], key=lambda r: (r["scenario"], r["db"])):
        stats = result.get("stats", {})
        if stats:
            table.add_row(
                result["scenario"],
                result["db"],
                f"{stats.get('mean_ms', 0):.2f}",
                f"{stats.get('median_ms', 0):.2f}",
                f"{stats.get('p95_ms', 0):.2f}",
                str(stats.get("count", 0)),
            )
        elif result.get("error"):
            table.add_row(
                result["scenario"],
                result["db"],
                f"[red]Error: {result['error']}[/red]",
                "",
                "",
                "",
            )

    console.print(table)


def compare_runs(baseline_id: str, current_id: str):
    """Compare two benchmark runs."""
    try:
        BenchmarkComparator.print_comparison(baseline_id, current_id)
    except FileNotFoundError as e:
        console.print(f"[red]Error: {e}[/red]")


def latest():
    """Show the latest benchmark run."""
    runs = BenchmarkComparator.get_runs()
    if not runs:
        console.print("[yellow]No benchmark runs found.[/yellow]")
        return

    latest_run = runs[-1]
    show_run(latest_run)


def trend(scenario: str, db: str):
    """Show performance trend for a scenario/database over time."""
    runs = BenchmarkComparator.get_runs()
    if not runs:
        console.print("[yellow]No benchmark runs found.[/yellow]")
        return

    data_points = []
    for run_id in runs:
        try:
            run_data = BenchmarkComparator.load_run(run_id)
            for result in run_data["results"]:
                if result["scenario"] == scenario and result["db"] == db:
                    stats = result.get("stats", {})
                    if stats:
                        data_points.append({
                            "run_id": run_id,
                            "timestamp": run_data.get("timestamp", ""),
                            "mean_ms": stats.get("mean_ms", 0),
                            "p95_ms": stats.get("p95_ms", 0),
                        })
                    break
        except Exception:
            pass

    if not data_points:
        console.print(f"[yellow]No data found for {scenario}/{db}[/yellow]")
        return

    console.rule(f"[bold]Trend: {scenario}/{db}[/bold]")

    table = Table(box=box.ROUNDED)
    table.add_column("Run ID", style="cyan")
    table.add_column("Timestamp", style="yellow")
    table.add_column("Mean (ms)", style="green")
    table.add_column("P95 (ms)", style="magenta")
    table.add_column("Trend", style="blue")

    prev_mean = None
    for point in data_points:
        trend_str = ""
        if prev_mean is not None:
            diff = point["mean_ms"] - prev_mean
            if diff > 5:
                trend_str = f"[red]↑ +{diff:.1f}[/red]"
            elif diff < -5:
                trend_str = f"[green]↓ {diff:.1f}[/green]"
            else:
                trend_str = "[yellow]→[/yellow]"

        table.add_row(
            point["run_id"],
            point["timestamp"][:16],
            f"{point['mean_ms']:.2f}",
            f"{point['p95_ms']:.2f}",
            trend_str,
        )
        prev_mean = point["mean_ms"]

    console.print(table)


def main():
    """Main CLI entry point."""
    if len(sys.argv) < 2:
        console.print(__doc__)
        sys.exit(1)

    command = sys.argv[1]

    if command == "list":
        list_runs()
    elif command == "show" and len(sys.argv) > 2:
        show_run(sys.argv[2])
    elif command == "compare" and len(sys.argv) > 3:
        compare_runs(sys.argv[2], sys.argv[3])
    elif command == "latest":
        latest()
    elif command == "trend" and len(sys.argv) > 3:
        trend(sys.argv[2], sys.argv[3])
    else:
        console.print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
