# Tsurugi Benchmark Notes

This repo now has separate benchmark entry points:

- `benchmark_read.py` for the point lookup / aggregation / FTS comparison
- `benchmark_write.py` for the concurrent OCC insert comparison
- `benchmark_batch_write.py` for a batch-oriented long-transaction write test

## Tsurugi tuning knobs documented in upstream docs

Relevant upstream settings from the Tsurugi docs:

- `sql.commit_response` can be set to `ACCEPTED`, `AVAILABLE`, `STORED`, or `PROPAGATED`
- `sql.scan_default_parallel` controls RTX scan parallelism
- `sql.thread_pool_size` controls SQL task scheduler threads
- `sql.default_partitions` controls the number of partitions for parallelizable relational operators
- `sql.stealing_enabled` lets the scheduler use idle CPU cores
- Docker runs need enough shared memory for Tsurugi sessions; the docs recommend increasing `--shm-size`

## What was measured here

The benchmark runs were repeated after reloading the dataset with `ingest.py`.

### Read benchmark, default Tsurugi settings

- PostgreSQL point lookup: about 4.35 ms average
- Elasticsearch point lookup: about 25.63 ms average
- Tsurugi point lookup: about 64.65 ms average
- PostgreSQL aggregation: about 64.56 ms average
- Elasticsearch aggregation: about 43.57 ms average
- Tsurugi aggregation: about 62.39 ms average
- PostgreSQL FTS: about 5.78 ms average
- Elasticsearch FTS: about 39.16 ms average
- Tsurugi FTS: about 61.81 ms average

### Batch-write benchmark, 10 workers x 1000 rows per worker

- PostgreSQL: about 33,195 rows/s
- Elasticsearch: about 6,264 rows/s
- Tsurugi: about 2,248 rows/s

### Single-worker read benchmark

- PostgreSQL point lookup: about 0.68 ms average
- Elasticsearch point lookup: about 3.95 ms average
- Tsurugi point lookup: about 5.18 ms average

## What this means

In this Python DB-API over TCP setup, Tsurugi did not beat PostgreSQL or Elasticsearch on the measured workloads. The limiting factors here are the client/runtime path and the fact that the current benchmark is not using a Tsurugi-native low-level client.

The best practical benchmark files to run in this repo are still:

- `uv run python benchmark_read.py`
- `uv run python benchmark_write.py`
- `uv run python benchmark_batch_write.py`

If you want a Tsurugi-first comparison that is more likely to favor Tsurugi, the next step is a lower-level client path or a benchmark rewritten around the client/runtime Tsurugi optimizes most strongly.
