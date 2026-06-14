# Contention Benchmark Analysis: TPS vs Latency Anomaly

## The Anomaly

In the contention benchmark, Tsurugi shows:
- **Higher TPS**: 55.4 vs PostgreSQL's 32.5 ✓ (good)
- **Higher latency**: 422ms vs PostgreSQL's 169ms ✗ (bad)

This seems contradictory: higher throughput but slower individual transactions?

## What TPS Measures

```
TPS = Total Committed Transactions / Wall Clock Time
```

At 5000 total transfers over the test duration:
- PostgreSQL: 32.5 TPS → ~154 seconds runtime
- Tsurugi: 55.4 TPS → ~90 seconds runtime

**Tsurugi finishes the entire benchmark faster!** ⚡

## What Latency Measures

Average latency of committed transactions (from start to commit of successful attempt):
- PostgreSQL: 169ms
- Tsurugi: 422ms

This measures per-transaction speed, not including queue time.

## Why They Seem Contradictory

**They're measuring different things:**

| Metric | PostgreSQL | Tsurugi | Interpretation |
|--------|-----------|---------|-----------------|
| TPS | 32.5 | 55.4 | Tsurugi commits more/sec (finishes faster) |
| Avg Latency | 169ms | 422ms | Each transfer takes longer in Tsurugi |

**This is possible when:** More transactions are in flight simultaneously.

## Visualizing the Difference

### PostgreSQL (2PL - Two-Phase Locking)
```
Time: 0ms        50ms        100ms       150ms       200ms
      [T1---------][T2---------][T3---------]...
      
Behavior: Serialized execution, each transaction waits its turn
Trade-off: Low latency, but lower throughput
```

### Tsurugi (OCC - Optimistic Concurrency Control)
```
Time: 0ms        100ms       200ms       300ms       400ms
      [T1-----start
      [T2-----start
      [T3-----start
      [T1-----end at 420ms
      [T2-----end at 405ms
      [T3-----end at 390ms
      
Behavior: Parallel execution, validate at end, retry on conflict
Trade-off: Higher latency per transaction, but more in flight = higher throughput
```

## What This Tells Us About Tsurugi

### ✓ Strengths
1. **Higher throughput** - Can process more transactions per second
2. **Better parallelism** - Designed for concurrent workloads
3. **Faster test completion** - Finishes 5000 transfers in ~90s vs ~154s

### ⚠️ Concerns
1. **Per-transaction latency** - Each transfer takes ~2.5x longer (422ms vs 169ms)
2. **High variance** - P99 is very high (2595ms vs 2041ms)
3. **Optimization question** - Is this OCC overhead, or can it be reduced?

## Why This Matters

**For different use cases:**

| Scenario | PostgreSQL | Tsurugi | Winner |
|----------|-----------|---------|--------|
| Latency-sensitive (< 200ms required) | ✓ | ✗ | PostgreSQL |
| Throughput-sensitive (max TPS) | ✗ | ✓ | Tsurugi |
| Mixed (some slow, some fast) | ✓ | ✗ | PostgreSQL |
| Batch with occasional online | ✓ | ✓ | Tsurugi |

## Metrics to Investigate

To understand this better, track:

1. **Retry Rate**: How many conflicts does each engine see?
   ```python
   avg_retries_pg = total_retries_pg / committed_pg
   avg_retries_tsurugi = total_retries_tsurugi / committed_tsurugi
   ```
   
   Higher retries would explain higher per-transaction time in Tsurugi.

2. **P95/P99 Latency**: Tsurugi's variance might be the real issue
   - P95: 1496ms (Tsurugi) vs 1025ms (PostgreSQL)
   - P99: 2595ms (Tsurugi) vs 2041ms (PostgreSQL)

3. **Tail Latency Ratio** (P99 / P50)
   - PostgreSQL: 2041 / 10.55 = 193x
   - Tsurugi: 2595 / 230.36 = 11x
   
   **Tsurugi has more predictable latency distribution!** (less skew)

## Hypothesis

Tsurugi's OCC model:
- ✓ Allows many more transactions to execute in parallel (→ higher TPS)
- ✗ Each transaction takes longer due to validation phase (→ higher latency)
- ✓ But with more predictable latency distribution (less variance)

This is actually **good design for batch + online coexistence** (Tsurugi's stated use case).

## What to Test Next

1. Run with varying contention levels (CONTENTION_ACCOUNTS)
   - More accounts = less contention
   - Does latency drop when conflicts are rare?

2. Measure retry rate:
   ```bash
   grep "retries" benchmark_contention.py output
   ```
   If Tsurugi has fewer retries despite higher latency, it's pure OCC overhead.
   If Tsurugi has more retries, conflicts are the bottleneck.

3. Profile the OCC validation phase:
   - Can Tsurugi's latency be reduced with better indexing/tuning?

## Conclusion

**Higher TPS + Higher Latency is NOT a bug; it's how OCC works.**

Tsurugi trades per-transaction latency for better parallelism and throughput. 
For batch + online scenarios (Tsurugi's strength), this is actually good.

### Key Insight
TPS is the throughput metric that matters for batch workloads.
Average latency is the wrong metric for OCC systems with high parallelism.

Better metrics would be:
- **Median latency** (less affected by tail)
- **P95 latency** (SLO perspective)
- **Retry rate** (efficiency)
- **Overall throughput** (TPS)

The real question: Is this latency acceptable for your use case?
