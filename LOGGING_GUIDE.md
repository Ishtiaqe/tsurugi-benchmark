# Benchmark Logging & Tracking System

This document describes the new logging system that automatically tracks all benchmark runs and allows historical analysis.

## Overview

The logging system automatically:
- Saves benchmark results with full metadata (timestamps, database versions, system info)
- Tracks historical performance trends
- Enables regression detection
- Provides comparison tools between runs

## Quick Start

### Running Benchmarks with Logging

Benchmarks are automatically logged! Just run them normally:

```bash
uv run python run_benchmarks.py
```

Results are saved to `benchmark_results/<timestamp>.json` automatically when you exit the program.

### Viewing Results

Use the CLI tool to analyze results:

```bash
# List all saved runs
python benchmark_cli.py list

# Show details of latest run
python benchmark_cli.py latest

# Show specific run
python benchmark_cli.py show 20240609_163000

# Compare two runs
python benchmark_cli.py compare 20240609_160000 20240609_163000

# Show performance trend for a scenario
python benchmark_cli.py trend "large_scan" "Tsurugi"
```

## Files

### Core Logging Module
- **benchmark_logger.py** - Core logging infrastructure
  - `BenchmarkLogger` - Main logging class
  - `BenchmarkResult` - Individual benchmark result
  - `BenchmarkComparator` - Analysis and comparison tools

### CLI Tool
- **benchmark_cli.py** - Command-line interface for log analysis

### Results Storage
- **benchmark_results/** - Directory containing all saved JSON results

## How Results Are Stored

Each run saves a JSON file with this structure:

```json
{
  "run_id": "20240609_163000",
  "timestamp": "2024-06-09T16:30:00.123456+00:00",
  "system": {
    "cpu_count": 8,
    "memory_kb": 16777216
  },
  "databases": {
    "postgresql": "PostgreSQL 15.3 (Debian 15.3-1.pgdg120+1) on x86_64-pc-linux-gnu...",
    "tsurugi": "tsurugi-dbapi 1.0.0",
    "elasticsearch": "8.9.0"
  },
  "results": [
    {
      "scenario": "large_scan",
      "db": "Tsurugi",
      "latencies": [1234.5, 1256.3, 1245.8, ...],
      "stats": {
        "count": 10,
        "min_ms": 1234.5,
        "max_ms": 1300.2,
        "mean_ms": 1256.3,
        "median_ms": 1255.0,
        "p95_ms": 1298.5,
        "p99_ms": 1300.2,
        "stdev_ms": 15.4
      },
      "wall_clock_s": 12.56,
      "error": null,
      "metadata": {}
    }
  ]
}
```

## Analyzing Results

### Performance Trends

Track how a database's performance changes over time:

```bash
python benchmark_cli.py trend "scan_scaling" "PostgreSQL"
```

Shows:
- Run ID and timestamp
- Mean latency over time
- P95 latency
- Trend indicator (↑ for degradation, ↓ for improvement, → for stable)

### Regression Detection

Compare two runs to find performance regressions:

```bash
python benchmark_cli.py compare baseline_run current_run
```

Shows:
- Performance change percentage
- ⚠ REGRESSION flag for >5% slowdown
- ✓ checkmark for improvements

### Detailed Analysis

View all statistics for a specific run:

```bash
python benchmark_cli.py show 20240609_163000
```

Shows:
- System information (CPUs, memory)
- Database versions
- Full statistics table with mean/median/p95/p99

## Integrating with Your Workflow

### Automated Regression Detection

Create a baseline:

```bash
# Run benchmarks and take note of the run ID
python benchmark_cli.py latest
# Output: 20240609_160000

# Later, after changes
python benchmark_cli.py compare 20240609_160000 20240609_163000
```

### Tracking Fixes

For the Tsurugi schema fixes mentioned in BENCHMARK_FLAWS.md:

1. **Before fixes**: Run benchmarks, note run ID
   ```bash
   python benchmark_cli.py latest  # e.g., 20240609_160000
   ```

2. **Apply fixes**: Add indexes to Tsurugi schema (already done in ingest.py)

3. **After fixes**: Run benchmarks again
   ```bash
   python benchmark_cli.py latest  # e.g., 20240609_163000
   ```

4. **Compare**:
   ```bash
   python benchmark_cli.py compare 20240609_160000 20240609_163000
   ```

   Expected improvement for queries with `WHERE amount > 100`:
   - 5-50x faster (due to index)

## Advanced Usage

### Custom Analysis

The logger saves full latency data, so you can write custom analysis:

```python
from benchmark_logger import BenchmarkComparator
import json

# Load a run
run = BenchmarkComparator.load_run("20240609_163000")

# Access raw data
for result in run["results"]:
    print(f"{result['scenario']}/{result['db']}: {result['stats']['mean_ms']:.2f}ms")
```

### Batch Comparisons

Compare multiple runs in sequence:

```bash
for run in $(python benchmark_cli.py list | grep -oE '\d{8}_\d{6}' | head -5); do
  echo "Run: $run"
  python benchmark_cli.py show $run | head -20
done
```

## Troubleshooting

### No Results Found

Results are only saved if benchmarks complete. Make sure:
1. Benchmarks run without errors
2. No early exit from the menu
3. `benchmark_results/` directory exists (created automatically)

### Incomplete Results

If a benchmark fails mid-run, partial results are still saved. Check the JSON for `"error": "..."` fields.

### Comparing Runs with Different Databases

If runs tested different databases, the comparison will only show overlapping scenarios. This is fine — focus on the databases you care about.

## Performance Expectations

After applying Tsurugi schema fixes from BENCHMARK_FLAWS.md:

| Scenario | Before | After | Expected Improvement |
|----------|--------|-------|----------------------|
| large_scan with index | ~10s | ~200ms | 50x |
| point_lookup | ~100ms | ~50ms | 2x |
| scan_scaling | ~5s | ~1s | 5x |

The amount index (critical fix #1) is the primary bottleneck.

## Next Steps

1. **Run baseline**: Get current performance baseline
2. **Apply fixes** from BENCHMARK_FLAWS.md (indexes are already added)
3. **Compare**: See improvement with `benchmark_cli.py compare`
4. **Monitor**: Continue monitoring with trends command
5. **Document**: Save run IDs for future reference

## Contributing

To extend the logging system:

1. **Add custom metrics**: Modify `BenchmarkResult.to_dict()` in benchmark_logger.py
2. **New analysis tools**: Add commands to benchmark_cli.py
3. **Export formats**: Add export methods to BenchmarkComparator
