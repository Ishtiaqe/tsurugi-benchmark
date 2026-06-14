"""
Benchmark logging and tracking system.

Saves all benchmark results with metadata for historical analysis and regression detection.
"""
import json
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
import statistics

from rich.console import Console
from rich.table import Table
from rich import box

console = Console()

RESULTS_DIR = Path(__file__).parent / "benchmark_results"
RESULTS_DIR.mkdir(exist_ok=True)


def get_system_info() -> dict:
    """Capture system and database version information."""
    info = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "system": {},
        "databases": {},
    }

    # CPU info
    try:
        result = subprocess.run(
            ["nproc"], capture_output=True, text=True, timeout=5
        )
        info["system"]["cpu_count"] = int(result.stdout.strip())
    except Exception:
        pass

    # Memory info
    try:
        result = subprocess.run(
            ["grep", "MemTotal", "/proc/meminfo"],
            capture_output=True, text=True, timeout=5
        )
        info["system"]["memory_kb"] = int(result.stdout.split()[1])
    except Exception:
        pass

    # PostgreSQL version
    try:
        from lib.db_utils import make_pg_connection
        conn = make_pg_connection()
        cur = conn.cursor()
        cur.execute("SELECT version()")
        info["databases"]["postgresql"] = cur.fetchone()[0]
        conn.close()
    except Exception as e:
        info["databases"]["postgresql"] = f"Error: {e}"

    # Tsurugi version
    try:
        import tsurugi_dbapi
        info["databases"]["tsurugi"] = f"tsurugi-dbapi {tsurugi_dbapi.__version__ if hasattr(tsurugi_dbapi, '__version__') else 'unknown'}"
    except Exception as e:
        info["databases"]["tsurugi"] = f"Error: {e}"

    # Elasticsearch version
    try:
        from lib.db_utils import make_es_client
        es = make_es_client()
        info["databases"]["elasticsearch"] = str(es.info()["version"]["number"])
    except Exception as e:
        info["databases"]["elasticsearch"] = f"Error: {e}"

    return info


class BenchmarkResult:
    """Single benchmark run result."""

    def __init__(self, scenario: str, db: str):
        self.scenario = scenario
        self.db = db
        self.latencies_ms = []
        self.wall_clock_s = 0.0
        self.error = None
        self.metadata = {}

    def add_latencies(self, latencies: list[float]):
        """Add latency measurements."""
        self.latencies_ms.extend(latencies)

    def add_metadata(self, key: str, value: Any):
        """Add custom metadata."""
        self.metadata[key] = value

    def to_dict(self) -> dict:
        """Convert to JSON-serializable dict."""
        stats = {}
        if self.latencies_ms:
            sorted_lats = sorted(self.latencies_ms)
            stats = {
                "count": len(sorted_lats),
                "min_ms": min(sorted_lats),
                "max_ms": max(sorted_lats),
                "mean_ms": statistics.mean(sorted_lats),
                "median_ms": statistics.median(sorted_lats),
                "p95_ms": sorted_lats[int(len(sorted_lats) * 0.95)],
                "p99_ms": sorted_lats[int(len(sorted_lats) * 0.99)],
                "stdev_ms": statistics.stdev(sorted_lats) if len(sorted_lats) > 1 else 0,
            }

        return {
            "scenario": self.scenario,
            "db": self.db,
            "latencies": self.latencies_ms[:100],  # Save first 100 for details, not all
            "stats": stats,
            "wall_clock_s": self.wall_clock_s,
            "error": self.error,
            "metadata": self.metadata,
        }


class BenchmarkLogger:
    """Centralized logging for all benchmark runs."""

    def __init__(self, run_id: Optional[str] = None):
        self.run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        self.results: list[BenchmarkResult] = []
        self.system_info = get_system_info()

    def add_result(self, result: BenchmarkResult):
        """Add a benchmark result to this run."""
        self.results.append(result)

    def save(self) -> Path:
        """Save all results to JSON file."""
        output = {
            "run_id": self.run_id,
            "timestamp": self.system_info["timestamp"],
            "system": self.system_info["system"],
            "databases": self.system_info["databases"],
            "results": [r.to_dict() for r in self.results],
        }

        output_file = RESULTS_DIR / f"{self.run_id}.json"
        output_file.write_text(json.dumps(output, indent=2))
        console.print(f"[green]✓[/green] Benchmark results saved to {output_file}")
        return output_file

    def print_summary(self):
        """Print summary table of results."""
        # Group by scenario
        by_scenario = defaultdict(list)
        for r in self.results:
            by_scenario[r.scenario].append(r)

        for scenario in sorted(by_scenario.keys()):
            console.rule(f"[dim]{scenario.replace('_', ' ').title()}[/dim]")

            table = Table(box=box.ROUNDED)
            table.add_column("Database", style="cyan")
            table.add_column("Mean (ms)", style="yellow")
            table.add_column("Median (ms)", style="yellow")
            table.add_column("P95 (ms)", style="yellow")
            table.add_column("P99 (ms)", style="yellow")
            table.add_column("Min (ms)", style="green")
            table.add_column("Max (ms)", style="red")

            for result in by_scenario[scenario]:
                if result.latencies_ms:
                    sorted_lats = sorted(result.latencies_ms)
                    n = len(sorted_lats)
                    table.add_row(
                        result.db,
                        f"{statistics.mean(sorted_lats):.2f}",
                        f"{statistics.median(sorted_lats):.2f}",
                        f"{sorted_lats[int(n * 0.95)]:.2f}",
                        f"{sorted_lats[int(n * 0.99)]:.2f}",
                        f"{min(sorted_lats):.2f}",
                        f"{max(sorted_lats):.2f}",
                    )
                elif result.error:
                    table.add_row(result.db, f"[red]Error: {result.error}[/red]")
                else:
                    table.add_row(result.db, "[dim]No data[/dim]")

            console.print(table)
            console.print()


class BenchmarkComparator:
    """Compare current run against historical baseline."""

    @staticmethod
    def load_run(run_id: str) -> dict:
        """Load a saved benchmark run."""
        result_file = RESULTS_DIR / f"{run_id}.json"
        if not result_file.exists():
            raise FileNotFoundError(f"Run {run_id} not found in {RESULTS_DIR}")
        return json.loads(result_file.read_text())

    @staticmethod
    def get_runs() -> list[str]:
        """List all saved benchmark runs."""
        return sorted([f.stem for f in RESULTS_DIR.glob("*.json")])

    @staticmethod
    def compare_runs(baseline_id: str, current_id: str) -> dict:
        """Compare current run against baseline.

        Returns dict with performance changes.
        """
        baseline = BenchmarkComparator.load_run(baseline_id)
        current = BenchmarkComparator.load_run(current_id)

        # Build lookup by scenario + database
        baseline_stats = {}
        for r in baseline["results"]:
            key = (r["scenario"], r["db"])
            baseline_stats[key] = r["stats"]

        current_stats = {}
        for r in current["results"]:
            key = (r["scenario"], r["db"])
            current_stats[key] = r["stats"]

        changes = {}
        for key in baseline_stats:
            if key in current_stats:
                baseline_mean = baseline_stats[key].get("mean_ms", 0)
                current_mean = current_stats[key].get("mean_ms", 0)
                if baseline_mean > 0:
                    pct_change = ((current_mean - baseline_mean) / baseline_mean) * 100
                    changes[key] = {
                        "baseline_ms": baseline_mean,
                        "current_ms": current_mean,
                        "change_pct": pct_change,
                        "is_regression": pct_change > 5,
                    }

        return changes

    @staticmethod
    def print_comparison(baseline_id: str, current_id: str):
        """Print formatted comparison report."""
        changes = BenchmarkComparator.compare_runs(baseline_id, current_id)

        console.rule(f"[bold]Benchmark Comparison: {baseline_id} vs {current_id}[/bold]")

        table = Table(box=box.ROUNDED)
        table.add_column("Scenario", style="cyan")
        table.add_column("Database", style="cyan")
        table.add_column("Baseline (ms)", style="yellow")
        table.add_column("Current (ms)", style="yellow")
        table.add_column("Change (%)", style="magenta")
        table.add_column("Status")

        regressions = []
        improvements = []

        for (scenario, db), stats in sorted(changes.items()):
            pct = stats["change_pct"]
            status_style = "red" if stats["is_regression"] else "green"
            status_text = "[red]⚠ REGRESSION[/red]" if stats["is_regression"] else "[green]✓[/green]"

            if stats["is_regression"]:
                regressions.append((scenario, db, pct))
            else:
                improvements.append((scenario, db, pct))

            table.add_row(
                scenario,
                db,
                f"{stats['baseline_ms']:.2f}",
                f"{stats['current_ms']:.2f}",
                f"{pct:+.1f}%",
                status_text,
            )

        console.print(table)

        if regressions:
            console.print("\n[red]Performance Regressions:[/red]")
            for scenario, db, pct in regressions:
                console.print(f"  • {scenario}/{db}: {pct:+.1f}%")

        if improvements:
            console.print("\n[green]Performance Improvements:[/green]")
            for scenario, db, pct in improvements:
                console.print(f"  • {scenario}/{db}: {pct:+.1f}%")


def create_result(scenario: str, db: str, latencies: list[float]) -> BenchmarkResult:
    """Helper to create a benchmark result."""
    result = BenchmarkResult(scenario, db)
    result.add_latencies(latencies)
    if latencies:
        result.wall_clock_s = sum(latencies) / 1000.0  # Approximate
    return result
