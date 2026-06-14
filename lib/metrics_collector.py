"""Thread-safe rolling-window metrics collector and post-run statistics helpers."""
import time
import threading
from collections import deque
from typing import NamedTuple


class Stats(NamedTuple):
    rate: float       # events per second in the last window
    avg_ms: float     # average latency (ms)
    p50_ms: float     # 50th-percentile latency (ms)
    p95_ms: float     # 95th-percentile latency (ms)
    p99_ms: float     # 99th-percentile latency (ms)
    total: int        # all-time event count


class MetricsCollector:
    """Lock-protected deque holding (timestamp, latency_ms) tuples."""

    def __init__(self, window_seconds: float = 1.0) -> None:
        self._window = window_seconds
        self._lock = threading.Lock()
        self._buf: deque[tuple[float, float]] = deque()
        self._total = 0

    def record(self, latency_ms: float) -> None:
        now = time.monotonic()
        with self._lock:
            self._buf.append((now, latency_ms))
            self._total += 1

    def get_stats(self) -> Stats:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            while self._buf and self._buf[0][0] < cutoff:
                self._buf.popleft()
            window_events = list(self._buf)
            total = self._total

        if not window_events:
            return Stats(rate=0.0, avg_ms=0.0, p50_ms=0.0, p95_ms=0.0, p99_ms=0.0, total=total)

        latencies = sorted(e[1] for e in window_events)
        n = len(latencies)
        rate = n / self._window
        avg_ms = sum(latencies) / n
        p50_ms = latencies[int(n * 0.50)]
        p95_ms = latencies[int(n * 0.95)]
        p99_ms = latencies[int(n * 0.99)]
        return Stats(rate=rate, avg_ms=avg_ms, p50_ms=p50_ms, p95_ms=p95_ms, p99_ms=p99_ms, total=total)


def compute_percentile_stats(latencies: list[float], wall_clock_seconds: float) -> dict:
    """Compute QPS + percentile breakdown from a flat list of latency values (ms)."""
    import pandas as pd
    if not latencies:
        return {"qps": 0.0, "avg_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "count": 0}
    s = pd.Series(latencies)
    return {
        "qps": len(latencies) / wall_clock_seconds if wall_clock_seconds > 0 else 0.0,
        "avg_ms": float(s.mean()),
        "p50_ms": float(s.quantile(0.50)),
        "p95_ms": float(s.quantile(0.95)),
        "p99_ms": float(s.quantile(0.99)),
        "count": len(latencies),
    }
