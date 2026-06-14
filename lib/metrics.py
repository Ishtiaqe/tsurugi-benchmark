"""System and DB-native metrics collection for the benchmark suite."""
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import psutil
from rich.console import Console
from rich.table import Table
from rich import box

console = Console()


# ---------------------------------------------------------------------------
# System-level metrics (psutil, sampled in a background thread)
# ---------------------------------------------------------------------------

@dataclass
class SystemSnapshot:
    cpu_pct: float
    mem_used_gb: float
    mem_pct: float
    disk_read_mbs: float
    disk_write_mbs: float
    net_sent_mbs: float
    net_recv_mbs: float


class SystemMonitor:
    """Background thread that samples psutil every `interval` seconds."""

    def __init__(self, interval: float = 1.0) -> None:
        self._interval = interval
        self._snapshots: list[SystemSnapshot] = []
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop_event.clear()
        self._snapshots.clear()
        # Prime baseline counters so the first delta is meaningful.
        psutil.cpu_percent(interval=None)
        self._prev_disk = psutil.disk_io_counters()
        self._prev_net = psutil.net_io_counters()
        self._prev_ts = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> list[SystemSnapshot]:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=self._interval * 3)
        return list(self._snapshots)

    def _run(self) -> None:
        while not self._stop_event.wait(self._interval):
            now = time.monotonic()
            elapsed = max(now - self._prev_ts, 0.001)

            cpu = psutil.cpu_percent(interval=None)
            mem = psutil.virtual_memory()

            disk = psutil.disk_io_counters()
            net = psutil.net_io_counters()

            disk_read_mbs = (disk.read_bytes - self._prev_disk.read_bytes) / elapsed / 1_048_576
            disk_write_mbs = (disk.write_bytes - self._prev_disk.write_bytes) / elapsed / 1_048_576
            net_sent_mbs = (net.bytes_sent - self._prev_net.bytes_sent) / elapsed / 1_048_576
            net_recv_mbs = (net.bytes_recv - self._prev_net.bytes_recv) / elapsed / 1_048_576

            self._snapshots.append(SystemSnapshot(
                cpu_pct=cpu,
                mem_used_gb=mem.used / 1_073_741_824,
                mem_pct=mem.percent,
                disk_read_mbs=max(disk_read_mbs, 0.0),
                disk_write_mbs=max(disk_write_mbs, 0.0),
                net_sent_mbs=max(net_sent_mbs, 0.0),
                net_recv_mbs=max(net_recv_mbs, 0.0),
            ))

            self._prev_disk = disk
            self._prev_net = net
            self._prev_ts = now

    def summary(self, snaps: list[SystemSnapshot]) -> dict[str, float]:
        if not snaps:
            return {
                "avg_cpu": 0.0, "peak_cpu": 0.0,
                "avg_mem_gb": 0.0, "avg_mem_pct": 0.0,
                "avg_disk_read_mbs": 0.0, "avg_disk_write_mbs": 0.0,
                "avg_net_sent_mbs": 0.0, "avg_net_recv_mbs": 0.0,
            }
        n = len(snaps)
        return {
            "avg_cpu": sum(s.cpu_pct for s in snaps) / n,
            "peak_cpu": max(s.cpu_pct for s in snaps),
            "avg_mem_gb": sum(s.mem_used_gb for s in snaps) / n,
            "avg_mem_pct": sum(s.mem_pct for s in snaps) / n,
            "avg_disk_read_mbs": sum(s.disk_read_mbs for s in snaps) / n,
            "avg_disk_write_mbs": sum(s.disk_write_mbs for s in snaps) / n,
            "avg_net_sent_mbs": sum(s.net_sent_mbs for s in snaps) / n,
            "avg_net_recv_mbs": sum(s.net_recv_mbs for s in snaps) / n,
        }


# ---------------------------------------------------------------------------
# DB-native metrics
# ---------------------------------------------------------------------------

@dataclass
class DBMetrics:
    cache_hit_ratio: float | None = None
    index_hit_ratio: float | None = None
    active_connections: int | None = None
    lock_waits: int | None = None
    deadlocks: int | None = None
    jvm_heap_used_pct: float | None = None
    extra: dict = field(default_factory=dict)
    error: str | None = None


def collect_pg_metrics(conn) -> DBMetrics:
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            # Cache hit ratio (whole database, not just benchmark table)
            cur.execute(
                "SELECT blks_hit, blks_read FROM pg_stat_database WHERE datname = current_database()"
            )
            row = cur.fetchone()
            total_blocks = (row[0] or 0) + (row[1] or 0)
            cache_hit = (row[0] / total_blocks) if total_blocks > 0 else None

            # Index hit ratio across all user tables
            cur.execute(
                "SELECT SUM(idx_scan), SUM(seq_scan) FROM pg_stat_user_tables"
            )
            row = cur.fetchone()
            total_scans = (row[0] or 0) + (row[1] or 0)
            index_hit = (row[0] / total_scans) if total_scans and total_scans > 0 else None

            # Active connections
            cur.execute(
                "SELECT COUNT(*) FROM pg_stat_activity WHERE state != 'idle'"
            )
            active_conns = cur.fetchone()[0]

            # Lock waits
            cur.execute(
                "SELECT COUNT(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
            )
            lock_waits = cur.fetchone()[0]

            # Deadlocks since last reset
            cur.execute(
                "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"
            )
            deadlocks = cur.fetchone()[0] or 0

        return DBMetrics(
            cache_hit_ratio=cache_hit,
            index_hit_ratio=index_hit,
            active_connections=active_conns,
            lock_waits=lock_waits,
            deadlocks=deadlocks,
        )
    except Exception as exc:
        return DBMetrics(error=str(exc)[:200])


def collect_es_metrics(es) -> DBMetrics:
    try:
        # JVM heap
        nodes_stats = es.nodes.stats(metric=["jvm", "http"])
        heap_pcts = []
        http_conns = 0
        for node in nodes_stats["nodes"].values():
            jvm = node.get("jvm", {})
            mem = jvm.get("mem", {})
            heap_pcts.append(mem.get("heap_used_percent", 0))
            http_conns += node.get("http", {}).get("current_open", 0)
        jvm_heap = sum(heap_pcts) / len(heap_pcts) if heap_pcts else None

        # Query cache hit ratio
        idx_stats = es.indices.stats(index="logs", metric=["query_cache"])
        qc = idx_stats.get("_all", {}).get("total", {}).get("query_cache", {})
        hit = qc.get("hit_count", 0)
        miss = qc.get("miss_count", 0)
        cache_hit = hit / (hit + miss) if (hit + miss) > 0 else None

        return DBMetrics(
            jvm_heap_used_pct=jvm_heap,
            active_connections=http_conns,
            cache_hit_ratio=cache_hit,
        )
    except Exception as exc:
        return DBMetrics(error=str(exc)[:200])


def collect_tsurugi_metrics() -> DBMetrics:
    # DB-native stats not exposed via the Python tsurugi-dbapi driver.
    # IPC-path diagnostics are Java/Tsubakuro only.
    return DBMetrics()


# ---------------------------------------------------------------------------
# Rich display
# ---------------------------------------------------------------------------

def _fmt(val: Any, fmt: str = "", suffix: str = "") -> str:
    if val is None:
        return "[dim]N/A[/dim]"
    if fmt:
        return format(val, fmt) + suffix
    return str(val) + suffix


def print_metrics_panel(
    db_name: str,
    sys_summary: dict[str, float],
    db_metrics: DBMetrics,
    tps: float,
    latencies_ms: list[float],
    errors: int,
    total_ops: int,
) -> None:
    import pandas as pd

    lat = pd.Series(latencies_ms) if latencies_ms else pd.Series([0.0])
    error_rate = (errors / total_ops * 100) if total_ops > 0 else 0.0

    table = Table(
        title=f"[bold]{db_name}[/bold] — Performance & Resource Metrics",
        box=box.ROUNDED,
        show_header=True,
        header_style="bold dim",
    )
    table.add_column("Metric", style="bold", min_width=24)
    table.add_column("Value", justify="right", min_width=18)
    table.add_column("Source / Notes", style="dim")

    # Application-level
    table.add_row("TPS / QPS", f"{tps:,.1f}", "transactions per second")
    table.add_row("Avg latency", f"{lat.mean():.2f} ms", "")
    table.add_row(
        "P50 / P95 / P99",
        f"{lat.quantile(0.50):.2f} / {lat.quantile(0.95):.2f} / {lat.quantile(0.99):.2f} ms",
        "",
    )
    table.add_row("Error rate", f"{error_rate:.1f}%", f"{errors} errors / {total_ops} ops")

    # System
    table.add_section()
    table.add_row(
        "CPU avg / peak",
        f"{sys_summary['avg_cpu']:.1f}% / {sys_summary['peak_cpu']:.1f}%",
        "psutil, sampled every 1 s",
    )
    table.add_row(
        "Memory avg",
        f"{sys_summary['avg_mem_gb']:.2f} GB  ({sys_summary['avg_mem_pct']:.1f}%)",
        "psutil virtual_memory()",
    )
    table.add_row(
        "Disk read / write",
        f"{sys_summary['avg_disk_read_mbs']:.2f} / {sys_summary['avg_disk_write_mbs']:.2f} MB/s",
        "psutil disk_io_counters() delta",
    )
    table.add_row(
        "Net sent / recv",
        f"{sys_summary['avg_net_sent_mbs']:.2f} / {sys_summary['avg_net_recv_mbs']:.2f} MB/s",
        "psutil net_io_counters() delta",
    )

    # DB-native
    table.add_section()
    if db_metrics.error:
        table.add_row("DB metrics error", f"[red]{db_metrics.error}[/red]", "")
    else:
        table.add_row(
            "Cache hit ratio",
            _fmt(db_metrics.cache_hit_ratio, ".1%") if db_metrics.cache_hit_ratio is not None
            else "[dim]N/A[/dim]",
            "pg_stat_database" if db_name == "PostgreSQL" else
            "ES query_cache" if db_name == "Elasticsearch" else
            "not exposed via Python API",
        )
        table.add_row(
            "Index hit ratio",
            _fmt(db_metrics.index_hit_ratio, ".1%") if db_metrics.index_hit_ratio is not None
            else "[dim]N/A[/dim]",
            "pg_stat_user_tables idx_scan/(idx+seq)" if db_name == "PostgreSQL" else
            "N/A for this engine",
        )
        table.add_row(
            "Active connections",
            _fmt(db_metrics.active_connections),
            "pg_stat_activity (state != idle)" if db_name == "PostgreSQL" else
            "ES HTTP current_open" if db_name == "Elasticsearch" else
            "not exposed via Python API",
        )
        table.add_row(
            "Lock waits",
            _fmt(db_metrics.lock_waits),
            "pg_stat_activity wait_event_type=Lock" if db_name == "PostgreSQL" else
            "N/A for this engine",
        )
        table.add_row(
            "Deadlocks",
            _fmt(db_metrics.deadlocks),
            "pg_stat_database.deadlocks" if db_name == "PostgreSQL" else
            "N/A for this engine",
        )
        if db_metrics.jvm_heap_used_pct is not None:
            table.add_row(
                "JVM heap used",
                f"{db_metrics.jvm_heap_used_pct:.1f}%",
                "ES nodes stats jvm.mem",
            )

    console.print()
    console.print(table)
    console.print()
