#!/usr/bin/env bash
# Research benchmark protocol — runs every workload for every database with
# IDENTICAL parameters per engine, one engine resident at a time (auto-docker),
# capturing all output into one master log file.
#
# Usage: ./run_full_suite.sh [output-file]
set -uo pipefail
cd "$(dirname "$0")"

TS=$(date +%Y-%m-%d_%H%M)
OUT="${1:-benchmark_results/full_run_${TS}.log}"
mkdir -p benchmark_results

# ── Research protocol parameters (identical for all three engines) ──────────
# 12 workers = host hardware thread count; every engine gets the same worker
# count, same iteration count, same dataset (1M rows), same 4GB memory cap.
export BENCH_SIZE=full                      # base profile; everything below overrides it
export READ_WORKERS=12 ITERATIONS_PER_THREAD=50            # 12×50×4 ops = 2,400 read queries/DB
export WRITE_WORKERS=12 WRITE_ITERATIONS=100               # 12×100 = 1,200 single-row inserts/DB
export CONTENTION_WORKERS=50 CONTENTION_ITERATIONS=100     # 50×100 = 5,000 committed transfers/DB
export STRENGTHS_SCAN_CONCURRENCIES=1,2,4,8,12
export STRENGTHS_SCAN_REPEATS=3
export STRENGTHS_WARMUP_ROUNDS=8
export STRENGTHS_LONGTXN_ROWS=200000 STRENGTHS_LONGTXN_CHUNK_SIZE=2000
export SCALE_SCAN_SAMPLES=5
export SCALE_ONLINE_WORKERS=8 SCALE_ONLINE_DURATION_S=30
export SCALE_BATCH_ROWS=200000
export COLUMNS=140

section () {
  {
    echo
    echo "================================================================================"
    echo "### $1"
    echo "### started $(date -Is)"
    echo "================================================================================"
  } | tee -a "$OUT"
}

run_bench () {
  local label="$1" bench="$2"
  section "${label}"
  # Menu inputs: db=0 (All), benchmark=N, <Enter> back to menu, q quit,
  # n = don't stop containers (the next benchmark manages them itself).
  printf '0\n%s\n\nq\nn\n' "$bench" \
    | uv run python run_benchmarks.py 2>&1 \
    | tee -a "$OUT"
}

section "Environment & protocol"
{
  echo "host: $(uname -srm), $(nproc) hardware threads"
  free -h | head -2
  docker compose version
  echo "dataset: $(wc -l < data/logs.jsonl) rows in data/logs.jsonl"
  echo "memory cap: 4GB per database container (PG shared_buffers=1GB, ES heap=2GB, Tsurugi in-memory)"
  echo "topology: all engines single-node, single-instance; ES index: 1 shard, 0 replicas; no clustering"
  echo "params: READ ${READ_WORKERS}w x ${ITERATIONS_PER_THREAD}i x 4 ops | WRITE ${WRITE_WORKERS}w x ${WRITE_ITERATIONS}i | CONTENTION ${CONTENTION_WORKERS}w x ${CONTENTION_ITERATIONS}i | LONGTXN ${STRENGTHS_LONGTXN_ROWS} rows | BATCH ${SCALE_BATCH_ROWS} rows"
} 2>&1 | tee -a "$OUT"

run_bench "W1 — Multi-user OLTP read mix: point lookup / aggregation / FTS / time-series window (all 3 DBs)" 1
run_bench "W2 — Real-time event ingestion: concurrent single-row inserts (all 3 DBs)"                        2
run_bench "W3 — Hotspot contention: serializable read-modify-write, OCC vs SSI (PG vs Tsurugi)"              3
run_bench "W4 — Strengths suite: parallel scan scaling / in-memory convergence / long-txn vs chunked (PG vs Tsurugi)" 4
run_bench "W5 — Batch + online coexistence at scale (all 3 DBs)"                                             5

section "Suite complete"
echo "ALL BENCHMARKS COMPLETE → $OUT" | tee -a "$OUT"
