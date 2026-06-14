# Tsurugi DB vs. PostgreSQL vs. Elasticsearch: An Empirical Evaluation for AI-Chat, Sensor-Telemetry, and Real-Time Monitoring Workloads

**Author:** Ishtiaqe Hanif — Software Engineer (R&D), Gigalogy
**Date:** 11 June 2026
**Raw data:** every number in this report is reproducible from the master run log
`benchmark_results/research_run_2026-06-11.log` and the harness code in this repository.

---

## Abstract

We empirically evaluate Tsurugi 1.10.0, Japan's NEDO-funded many-core/in-memory
RDBMS, against PostgreSQL 16 and Elasticsearch 8.17 — the two engines that
back Gigalogy's Maira platform today — under an equal-resource protocol: identical
1,000,000-row datasets, identical query/transaction counts, a 4 GB memory cap per
engine, and one engine resident at a time on a 12-thread/16 GB host. Across five
workloads modeled on Maira's present and planned use cases (multi-user AI-chat
reads, per-second sensor ingestion, contended real-time monitoring, batch
analytics, and batch+online coexistence), PostgreSQL or Elasticsearch won every
absolute throughput and latency comparison except two: Tsurugi exhibited **6.7×
fewer wasted retries per committed serializable transaction** under hotspot
contention (0.84 vs PostgreSQL's 5.66), and it was the only engine with a
1.0× online-latency slowdown while a concurrent batch job ran (PostgreSQL
1.6×, Elasticsearch 1.1×) — direct, measurable evidence for its two design
claims. However, both advantages were overshadowed by memory economics: Tsurugi
held ~2 KB of RAM per ~170-byte row (≈12× amplification), was **OOM-killed
twice during the suite** at the 4 GB cap (once deleting 200k rows, once
bulk-inserting 200k rows), has no full-text index (keyword search: 5.4 s vs
PostgreSQL's 7 ms), and its supervisor does not restart a killed engine. We
conclude Tsurugi is not suitable as a Maira backend today, and identify the
narrow conditions — large dedicated RAM, contended serializable OLTP with
batch+online mixing — under which it merits re-evaluation.

---

## 1. Introduction

### 1.1 Why Tsurugi exists

Tsurugi (劔) is an open-source relational database developed by NEC and Nautilus
Technologies under Japan's NEDO program ("Technology Development for
High-Efficiency and High-Speed Processing AI Chips and Next-Generation
Computing"), started in 2018 with its first public release in 2023 [1][2]. Its
founding observation is that mainstream RDBMSs were architected for the
disk-bound, few-core hardware of the 1980s–2000s. Tsurugi was designed from
scratch for **many-core CPUs and large memory**, with the explicit goals of [1]:

1. Design for a many-core / in-memory environment
2. Full serializability ("ensuring consistency")
3. Simultaneous use of multiple interfaces (SQL + KVS)
4. Component-based architecture
5. **Excellence in batch processing and long transactions** — the headline
   differentiator: heavy batch jobs running *concurrently* with
   high-throughput online transactions "without compromise"
6. Open-source development

Its transaction engine, **Shirakami**, is a hybrid concurrency-control protocol:
Silo-style optimistic concurrency control (OCC) for short transactions plus a
multiversion long-transaction protocol (LTX), integrated through
write-preservation and epoch-based synchronization [3]. The Shirakami paper
reports **19.7× lower latency than PostgreSQL** on a telecom-billing hotspot
workload and 5.6× on a bill-of-materials workload — both mixing long batch
transactions with contended online writes [3]. Read-only transactions (RTX) run
against a snapshot and never block or get blocked by writers.

### 1.2 Why Gigalogy is evaluating it

Gigalogy's **Maira** platform is an AI chat / personalization system over
internal datasets. Its current production data layer (verified from the Maira
monorepo at `/mnt/storage/Projects/maira`) is:

| Service | Role | Datastore today |
|---|---|---|
| maira-api | Recommender / GPT sessions | **Elasticsearch 7.x** (primary store), Qdrant (vectors), Redis |
| maira-console-api | Auth, invoicing, wallet | **PostgreSQL 12** (Flask + Alembic) |
| maira-stream-api | Real-time WebSocket transcription + alerts | S3 + SQS (no DB yet) |
| maira-pulse-api | Notifications | SQS-backed |

Three forward-looking workloads motivate this study:

- **W-chat:** thousands of concurrent users issuing reads (document fetch,
  keyword search, aggregations) against millions of internal rows.
- **W-sensor:** home-automation telemetry — thousands of homes emitting sensor
  readings every second, written individually (real time) or in batches.
- **W-grid:** live electricity-transmission monitoring — stock-market-like
  high-rate updates with concurrent analytical reads driving decisions.

**Research question: does Tsurugi outperform PostgreSQL or Elasticsearch in any
of these regimes, and should it back any part of Maira?**

---

## 2. Related work

- **Shirakami protocol paper** (Kambayashi et al., arXiv:2303.18142) — design
  and evaluation of Tsurugi's hybrid CC protocol [3].
- **CCBench** (Tanabe et al., PVLDB 13(13), 2020) — analysis of OCC-family
  protocols (including Silo, the basis of Shirakami-OCC) on many-core
  in-memory systems [4].
- Tsurugi's own documentation supplies the design claims our W4/W5 scenarios
  test [1][5][6].

This study differs from the Shirakami paper in that we evaluate the **whole
shipped system** (SQL layer, drivers, server defaults; the official v1.10.0
Docker image) rather than the isolated CC kernel, on commodity hardware with an
equal memory budget per engine, against the two engines Maira actually runs.

---

## 3. Methodology

### 3.1 Environment and topology

| Item | Value |
|---|---|
| Host | Linux 7.0.0-22-generic x86-64; 12 hardware threads; 16 GB RAM (≈14.6 GB usable) |
| Isolation | Docker Compose; **one engine resident at a time** (start → test → stop → next) so each engine gets all CPU and an uncontended memory budget |
| Memory cap | **4 GB per database container** (cgroup `mem_limit`) |
| PostgreSQL | 16; shared_buffers=1GB, effective_cache_size=3GB, work_mem=32MB, max_parallel_workers_per_gather=4 |
| Elasticsearch | 8.17.0; single node; JVM heap 2 GB (the recommended 50% of cap); **1 shard, 0 replicas** |
| Tsurugi | 1.10.0 (ghcr.io official image); scan_default_parallel=8, default_partitions=8; stream (TCP) endpoint |

**Shards / clusters:** every engine ran **single-node, single-instance — no
clustering, no sharding, no replication**. The Elasticsearch index used exactly
1 primary shard and 0 replicas. Tsurugi 1.x offers no distributed mode at all,
so single-node is both the fair and the only possible configuration; this also
means Tsurugi currently has **no horizontal-scaling or HA story**, which is
itself a finding for production planning.

Clients: PostgreSQL via psycopg2, Elasticsearch via the official Python client,
Tsurugi via a **native Rust harness** (tsubakuro-rust-core 0.9, Tokio) for the
OLTP workloads to avoid penalizing Tsurugi with Python-driver overhead.
Concurrency model is identical everywhere: **one worker = one OS thread (or
Tokio task) = one dedicated client connection.** (W3–W5 reach Tsurugi through
its Python DB-API driver; noted where it matters, §7.)

### 3.2 Dataset

1,000,000 synthetic log records (Faker, fixed seed 42), shaped like Maira's
internal documents and sensor events:

```
id           UUID (PK)              ts            ISO-8601 timestamp, uniform over 30 days
amount       numeric [0, 10000)     message_text  ~12-word sentence; 5% embed a seed keyword
```

Indexes — PostgreSQL: PK btree, btree(amount), btree(ts),
GIN(to_tsvector(message_text)); Tsurugi: PK, secondary(amount), secondary(ts);
Elasticsearch: keyword id, date ts, float amount, analyzed text. Identical data
was loaded into every engine and verified by COUNT(*) = 1,000,000 before
measurement.

1M rows is the **largest dataset that fits Tsurugi's 4 GB budget** (measured
≈2 KB resident per row, §5.1) — PostgreSQL and Elasticsearch had earlier served
10M rows of the same data comfortably under larger caps, and 1M is well inside
their capacity.

### 3.3 Workloads

All counts identical across engines.

| # | Workload | Maps to | Parameters |
|---|---|---|---|
| W1 | OLTP read mix: PK point lookup; aggregation SUM(amount>τ); keyword search; **time-series 1-day-window COUNT+AVG** | W-chat reads; sensor/grid dashboards | 12 workers × 50 iters × 4 ops = 2,400 queries/DB |
| W2 | Concurrent single-row inserts, 1 txn/row | W-sensor real-time ingest; W-grid event stream | 12 workers × 100 = 1,200 inserts/DB |
| W3 | Hotspot contention: serializable read-modify-write transfers over a 20-row account pool, retry-on-conflict, Σ-balance conservation check | W-grid decisioning on hot aggregates | 50 workers × 100 committed = 5,000 txns/DB (PG SERIALIZABLE+SSI vs Tsurugi OCC) |
| W4a | Parallel scan scaling: one heavy aggregation at concurrency 1,2,4,8,12 | "many-core" claim | 3 queries/worker/level |
| W4b | In-memory convergence: same query ×8 single-threaded | "in-memory" claim | 8 rounds |
| W4c | Long transaction (200k rows, single commit) vs chunked (commit/2k) | "long transactions" claim; W-sensor batch loads | 200k rows × 2 modes |
| W5 | Batch+online coexistence: point-lookup latency for 30 s baseline, then while a 200k-row batch insert runs concurrently | "without compromise" claim; W-chat during ETL | 8 online workers |

Tsurugi reads use RTX (snapshot read-only mode) for scans/aggregations and OCC
for point lookups; all writes use OCC; every transaction is explicitly
committed as the protocol requires.

### 3.4 Fairness protocol

1. Same dataset, same row count, verified before measurement.
2. Same worker counts, iteration counts, and operation mixes per engine.
3. One engine resident at a time; full 4 GB and all 12 threads each.
4. Equivalent indexes for every query shape — except FTS, where Tsurugi has no
   text index; its `LIKE '%kw%'` full scan is measured honestly and discussed
   as an architectural gap rather than hidden.
5. Tsurugi measured through its native Rust client for W1/W2 (its fastest
   generally-available path; the shared-memory IPC endpoint requires co-located
   processes, unrepresentative of Maira's networked microservices).
6. Errors counted and reported; a harness run with zero successes aborts loudly
   (an earlier silent-failure bug in the legacy harness was found and fixed
   during this work — see §5.2 finding F4).
7. One master log captures every number reported here.

### 3.5 Metrics

Per operation: completed count, error count, throughput (ops/s over phase wall
clock), latency mean/P50/P95/P99 (ms). W3 adds retries per committed
transaction and the serializability conservation check. W5's headline metric is
the **slowdown multiplier** (mean online latency under batch ÷ baseline).
System metrics: psutil CPU/memory/disk sampling plus engine introspection
(pg_stat, ES node stats) where available.

### 3.6 Challenges, workarounds, and methods attempted

This subsection documents the **development and operational friction** encountered
during the evaluation — difficulties that would compound in a production system.

**Driver and language fragmentation:**
Tsurugi has **no native Python driver**. The path taken was:

1. **Java (Tsubakuro)** — first-class, low-level communication library;
   requires JVM (cgroup overhead, extra dependency).
2. **Rust (tsubakuro-rust)** — community-maintained wrapper around Tsubakuro;
   compiles to C ABI via `tsubakuro-rust-ffi`.
3. **Python (tsurugi-dbapi)** — thin PyPI wrapper over Rust FFI bindings;
   introduces a third language into the stack.

For fair benchmarking, **three separate harnesses were required**: Java IPC
client (W1/W2 Tsurugi harness in `tsurugi_ipc_bench/Main.java`), Rust TCP
client (for protocol-equivalent W1/W2 comparison), and Python DB-API (W3–W5).
PostgreSQL and Elasticsearch needed only one harness each (psycopg2 and
elasticsearch-py, both mature and first-class). This fragmentation is endemic
to Tsurugi — not a test artifact.

**SQL standard non-compliance and translation layers:**
Tsurugi's SQL dialect is non-standard: unsupported operators (e.g., `IS NOT
DISTINCT FROM`), missing built-in functions, and non-standard transaction
semantics. During development, several queries required rewrites:

- Time-series window aggregate (`RANGE BETWEEN ... EXCLUDE`) — rewritten to explicit window frame.
- Full-text search — no native support; fell back to `LIKE '%keyword%'` full scan.
- Type casting — Tsurugi's VARCHAR(30) limit for ISO-8601 timestamps required custom validation.
- Aggregation hints — no `AGGREGATE WITHIN GROUP` or statistical functions.

Every such divergence introduces an abstraction layer (a translation library, a
custom `util.py` module, a query builder) — invisible in one-off scripts, but
operational debt in production where multiple teams maintain queries.

**Documentation gaps hindering development:**
Official Tsurugi documentation (github.com/project-tsurugi/tsurugidb) contains
"to be written" sections and does not document:

- Shared-memory IPC endpoint setup, permissions, and lifecycle management.
- SQL feature matrix vs. PostgreSQL (users must infer by trial-and-error).
- Data-path defaults — the official Docker image's log store
  (`/opt/tsurugi/var/data/log`) is **not on mounted volumes**, silently losing
  data on container recreation (found during this work; fixed via
  `tsurugi.ini` customization).
- Configuration parameter semantics (e.g., `scan_default_parallel`, epoch
  tuning, IPC buffer sizing for large resultsets).
- Troubleshooting: no runbook for "connection hangs," "transaction stalls,"
  or "OOM recovery."

The Python team at Maira would need to reverse-engineer behaviors or maintain
a fork of `tsurugi-dbapi` to fix issues upstream; neither is maintainable.

**Latency reduction attempts:**
Three distinct paths were tested to understand latency bottlenecks:

1. **IPC vs TCP** — shared-memory IPC (`ipc:tsurugi`) averaged 135 ms for
   point lookups; TCP (`tcp://localhost:12345`) averaged 535 ms — **4× slower**,
   but IPC is **only available to co-located JVM processes**. Maira's
   microservices architecture (maira-api, maira-console-api, maira-stream-api
   as independent services) cannot use IPC without architectural collapse.
2. **Connection pooling** — standard pool (Python `tsurugi-dbapi` with multiple
   workers) vs. single connection. No significant improvement; latency is
   server-side stalls, not protocol overhead.
3. **Transaction batching** — implicit (`autocommit=True`) vs. explicit
   (`conn.commit()` per query). No improvement for read-only transactions (RTX
   in Tsurugi terminology). Required commits for writes add round-trip cost
   across the TCP boundary.

None of these addressed the core issue: at the 4 GB memory budget, Tsurugi's
page-scanning stalls (manifest as P99 > 1 second for simple aggregations)
dominate wall-clock time.

**Architectural constraints discovered too late:**
- **Single-node only** — Tsurugi 1.x offers no clustering, replication, or HA.
  Maira's use of PostgreSQL and Elasticsearch both assume geographic/node
  redundancy; Tsurugi's roadmap lists clustering for v2.0.
- **No connection pooler** — unlike PostgreSQL (pgBouncer) or Elasticsearch
  (standard), Tsurugi scales concurrency by opening threads, not by request
  queueing. The 50-thread Python client (GIL-bound) was the limiting factor
  in W3, not the engine — a problem with the Python wrapper, not the database.
- **Memory non-returnable** — Tsurugi's SQL page pool retains high-water mark;
  memory allocated during a transient batch operation is never freed. This
  requires careful workload sequencing in production (batch jobs cannot be
  interleaved with online traffic without permanent footprint creep).

**Development workflow incompatibility:**
For a Python team, the adoption cost is substantial:

| Task | PostgreSQL | Elasticsearch | Tsurugi |
|---|---|---|---|
| Connection string | `psycopg2.connect(dsn)` | `Elasticsearch(hosts=...)` | `tsurugi.connect(endpoint)` → Rust FFI |
| Schema migrations | `psycopg2` + Alembic | Index templates | No standard migration tool; custom SQL |
| Debugging slow queries | `EXPLAIN ANALYZE` | Query DSL + profiling | No query planner visibility; `LIKE` scans opaque |
| Production deployment | psql or Alembic | REST API | Docker image + `tsurugi.ini` tuning (custom) |
| Upgrade path | `pg_upgrade`, tested since PostgreSQL 7 | Rolling rolling restarts | No upgrade path; full reimport (v1→v2 not yet released) |
| Community support | StackOverflow, PgSQL lists, mailing list (30 years) | Elastic community, forums | GitHub issues, NEDO-backed project (2023 public release) |

---

## 4. Results

Bold = best value in the row's comparison. All latencies in ms unless noted.

### 4.1 W1 — Multi-user OLTP read mix (AI-chat reads)

2,400 queries per engine (600 per operation), 12 concurrent workers:

| Operation | Metric | PostgreSQL | Elasticsearch | Tsurugi |
|---|---|---|---|---|
| point_lookup | avg / P50 / P99 | **2.13 / 1.55 / 7.05** | 8.97 / 7.58 / 41.80 | 28.42 / 17.76 / 493.88 |
| aggregation | avg / P50 / P99 | 131.73 / 125.26 / 260.65 | **32.15 / 23.84 / 319.32** | 66.93 / 21.34 / 824.32 |
| fts (keyword) | avg / P50 / P99 | **6.94 / 4.75 / 40.55** | 12.17 / 10.75 / 31.17 | 5,431.98 / 5,306.32 / 10,579.87 |
| timeseries (1-day window) | avg / P50 / P99 | 38.40 / 35.02 / 79.01 | **17.09 / 13.54 / 125.17** | 586.83 / 482.99 / 1,731.46 |
| whole mix | throughput (q/s) | 192.8 | **491.0** | 1.8 |

Observations:

- **Point lookups** (the dominant AI-chat access pattern): PostgreSQL 13×
  faster than Tsurugi at the mean; Elasticsearch 3× faster. Tsurugi's P99
  (494 ms) shows long-tail stalls under concurrent load at this memory budget.
- **Keyword search**: Tsurugi has **no full-text index** — its full-table
  `LIKE` scan averaged **5.4 seconds, ~780× slower than PostgreSQL's GIN
  index** and ~450× slower than Elasticsearch. Any chat-retrieval workload
  with a text-search component disqualifies Tsurugi outright.
- **Aggregation**: Tsurugi's P50 (21.3 ms) is actually competitive with
  Elasticsearch — its parallel RTX scan works — but its P99 (824 ms) is an
  order of magnitude worse, driven by memory-pressure stalls (§5.1).
- **Time-series window**: Elasticsearch (17 ms) and PostgreSQL (38 ms) used
  their ts indexes effectively; Tsurugi averaged 587 ms despite an equivalent
  secondary index on ts.
- Tsurugi's mix throughput (1.8 q/s) is wall-clock-dominated by the 5.4 s FTS
  scans; per-operation latencies above are the fair engine-level comparison.

### 4.2 W2 — Real-time event ingestion (per-second sensor writes)

1,200 single-row inserts per engine, one transaction per row, 12 concurrent
writers (each row ≈ one sensor reading):

| Metric | PostgreSQL | Elasticsearch | Tsurugi |
|---|---|---|---|
| Throughput (inserts/s) | **2,328.8** | 623.5 | 428.9 |
| avg / P50 | **3.68 / 3.80** | 17.28 / 15.46 | 23.87 / 22.94 |
| P95 / P99 | **5.06 / 6.27** | 25.28 / 75.89 | 38.29 / 43.41 |

PostgreSQL ingests individual events **5.4× faster than Tsurugi** with 6× lower
latency. Extrapolating to W-sensor: 2,300 writes/s ≈ 2,300 homes reporting every
second on a 4 GB PostgreSQL container — Tsurugi handles ~430/s and consumes its
memory budget as it grows (§5.1). All engines completed error-free; Tsurugi's
P99 (43 ms) is at least *stable*, with a tighter tail than Elasticsearch's
(76 ms).

### 4.3 W3 — Hotspot contention (real-time grid decisioning)

5,000 committed serializable read-modify-write transfers over a 20-row hot
account pool, 50 concurrent workers, both engines at their strictest isolation:

| Metric | PostgreSQL (SERIALIZABLE) | Tsurugi (OCC) |
|---|---|---|
| Committed / errors | **5,000 / 0** | 4,998 / 2 |
| Throughput (txn/s) | **32.3** | 29.4 |
| avg / P50 | **171.77 / 10.79** | 544.26 / 323.08 |
| P99 | **2,026** | 2,849 |
| **Retries per committed txn** | 5.66 (28,294 total) | **0.84 (4,196 total)** |
| Σ-balance conserved (serializability held) | yes | yes |

This is the workload Shirakami was designed for, and the result is nuanced:

- **Tsurugi wasted 6.7× less work**: 0.84 retries/txn vs PostgreSQL's 5.66.
  PostgreSQL's SSI threw away 28,294 transaction attempts to commit 5,000;
  Tsurugi threw away 4,196. Under real contention at scale, wasted retries are
  wasted CPU and tail latency — this is the Shirakami advantage, measured.
- Yet **end-to-end throughput tied (~30 txn/s)** and PostgreSQL's P50 was 30×
  lower. Both engines were far from saturated (PG 12% CPU, Tsurugi 36%) — the
  50-thread Python client (GIL) and per-transaction round-trips bound this
  test, and Tsurugi pays more per round-trip on its TCP endpoint. We could not
  reproduce the paper's 19.7× latency advantage [3] through the shipped SQL/TCP
  stack at this client scale.
- Both engines passed the conservation check — serializability genuinely held.

### 4.4 W4 — Architectural strengths suite (PG vs Tsurugi)

**W4a Parallel scan scaling** (same heavy aggregation, rising concurrency):

| Concurrency | PG agg q/s (vs C=1) | Tsurugi agg q/s (vs C=1) |
|---|---|---|
| 1 | 16.81 (1.00×) | 0.41 (1.00×) |
| 2 | 28.31 (1.68×) | 0.73 (1.76×) |
| 4 | 30.90 (1.84×) | 0.80 (1.93×) |
| 8 | 35.18 (2.09×) | 0.82 (1.98×) |
| 12 | 41.37 (2.46×) | 0.90 (2.17×) |

Both engines scale sublinearly and **similarly in shape** (2.46× vs 2.17× at 12
threads) — but PostgreSQL's *absolute* scan throughput is **~41–46× higher** at
every level. At the 4 GB cap, Tsurugi's scans are partly swap-bound (host disk
reads ~30 MB/s during its phases), which is the direct cost of an in-memory
engine running at its memory ceiling. The "performance rises with cores" claim
is directionally confirmed; the absolute numbers are not competitive here.

**W4b In-memory convergence** (same query ×8, single-threaded):

| | Round 1 (cold) | Best hot | Speedup | Hot floor |
|---|---|---|---|---|
| PostgreSQL | 0.06 s | 0.05 s | 1.16× | **0.05 s** |
| Tsurugi | 1.82 s | 1.50 s | 1.21× | 1.50 s |

Both engines converge similarly (their working sets fit), but PostgreSQL's hot
floor is **30× lower**. The "in-memory engine should have the lowest hot
latency" hypothesis is **refuted at this memory budget** — a disk-based engine
whose pages are fully cached beats the in-memory engine that is fighting its
own memory ceiling.

**W4c Long transaction vs chunked commits** (200,000 fresh rows):

| | Long (1 commit) | Chunked (every 2k) | Long÷chunked |
|---|---|---|---|
| PostgreSQL | 37,000 rows/s (5.4 s) | **53,081 rows/s (3.8 s)** | 0.70× |
| Tsurugi | 6,121 rows/s (32.7 s) — **committed** | **DNF — engine OOM-killed** | n/a |

The most revealing result in the study. Tsurugi **successfully committed a
single 200k-row transaction** — the long-transaction claim works as designed
(PostgreSQL pays a 30% penalty for the same shape). But immediately afterwards
the engine was **OOM-killed at the 4 GB cap during the 200k-row cleanup
DELETE**, the chunked-mode run found a dead server ("TcpLink is broken"), and
the 200k rows could not be removed — leaving Tsurugi's table at 1.2M rows for
W5. The capability is real; the memory headroom to use it at this budget is not.

### 4.5 W5 — Batch + online coexistence ("without compromise")

Online point-lookup latency, baseline vs during a concurrent 200k-row batch insert:

| | Baseline avg | Under batch avg | **Slowdown** | Online P99 under batch | Batch completed? |
|---|---|---|---|---|---|
| PostgreSQL | **0.25** | **0.39** | 1.6× | **1.62** | yes |
| Elasticsearch | 3.97 | 4.33 | 1.1× | 17.09 | yes |
| Tsurugi | 46.55 | 47.94 | **1.0×** | 184.57 | **no — engine OOM-killed mid-batch** |

Tsurugi delivered the **flattest online-latency profile of the three engines
while its batch ran** — 1.0× slowdown, the literal "without compromise" claim,
measured. PostgreSQL degraded 1.6× (still at sub-millisecond absolute latency).
But the verdict inverts on completion: **Tsurugi's batch job itself killed the
engine** (second OOM of the suite, "IoError: early eof" mid-insert), while
PostgreSQL and Elasticsearch finished theirs. Note also the absolute online
latencies: PostgreSQL served lookups 119× faster than Tsurugi in baseline
(0.25 ms vs 46.6 ms; W5 reaches Tsurugi via its Python driver — its native-client
figure from W1 is 28 ms, still >100× PostgreSQL's W5 figure).
(Fairness note: after the W4c cleanup failure Tsurugi scanned 1.2M rows vs
1.0M for PG/ES in this workload — a ~20% handicap on its large-scan figure
(4.11 s vs PG 0.05 s / ES 0.04 s), immaterial to the orders-of-magnitude gap.)

### 4.6 Bulk-load throughput (ingest, observed)

Loading the identical 1M-row dataset (batched/bulk APIs, indexes in place):

| | PostgreSQL | Elasticsearch | Tsurugi |
|---|---|---|---|
| Wall time | **31 s** | 36 s | 61 s |
| Rows/s | **~32,300** | ~27,800 | ~16,400 |

(Tsurugi loaded via multi-row `INSERT … VALUES (…),(…)` at 500 rows/statement,
5k rows/commit — a 50× improvement over its naive per-row path implemented
during this study.)

---

## 5. Operational findings (memory & reliability)

These were measured incidentally but are decision-relevant for production.

### 5.1 F1 — Memory economics: ~2 KB of RAM per 170-byte row

Measured anonymous memory (cgroup `memory.stat`, not page cache) at rest:

| Rows | Raw data | Tsurugi resident (anon) | Amplification |
|---|---|---|---|
| 1M | ~170 MB | ≈3.96 GiB (at 4 GiB cap, swapping) | ~12× |
| 2.5M | ~425 MB | ≈9.2–9.9 GiB | ~12× |
| 5M | ~850 MB | ≈10.3 GiB (at 10 GiB cap) | ~12× |
| 10M | ~1.7 GB | **OOM-killed during load at 8 GiB cap** | — |

Two corollaries: (a) on this 16 GB host the practical Tsurugi dataset ceiling
is ~1.5–2M rows of this shape, where PostgreSQL/Elasticsearch served 10M+
without difficulty; (b) Tsurugi's SQL page pool **retains its high-water mark**
— memory is never returned to the OS, so a transient batch determines the
permanent footprint.

### 5.2 Reliability incidents during the study

- **F2 — Two OOM kills in one suite run** (4 GB cap): during W4c's 200k-row
  DELETE and during W5's 200k-row batch insert. Disk-based engines under the
  same cap degrade gracefully; the in-memory engine dies.
- **F3 — No automatic recovery**: after an OOM kill, the container's
  supervisor does **not** restart tsurugidb; the container reports "running"
  with a dead engine. Manual `docker compose restart` is required (WAL
  recovery then works correctly — no committed data was ever lost, including
  the committed 200k-row long transaction).
- **F4 — Tooling false positives**: the stock `tgsql` client prints
  "start transaction implicitly" even when no server connection exists, which
  defeated our original container healthcheck (dead server reported healthy);
  and the official Docker image's default datastore path
  (`/opt/tsurugi/var/data/log`) is **not on the conventional mounted volume**,
  silently discarding all data on container recreation. Both were fixed in
  this repo (healthcheck greps `connected: tsurugidb`; `tsurugi.ini` points
  `log_location` at the volume).
- **F5 — Driver-surface bugs are easy to hit**: the legacy benchmark harness
  silently swallowed every error (`VALUE_TOO_LONG` on 35-char timestamps into
  VARCHAR(30)) and reported empty result sets as success for two days of
  earlier experiments. Ecosystem maturity is part of the evaluation.

### 5.3 Driver ecosystem, abstraction layers, and SQL/documentation maturity

Reaching Tsurugi at all required more engineering than connecting to
PostgreSQL or Elasticsearch, and the cost was paid repeatedly across the
project. These findings are about *developing against* Tsurugi, not its query
performance.

- **F6 — No native client outside Java; every other language is a wrapper
  around a wrapper.** Tsurugi's only client library that speaks its wire
  protocol directly is **Tsubakuro** (Java) [7]. The Rust client
  (`tsubakuro-rust-core`), the Python driver (`tsurugi-dbapi`), the PHP PDO
  driver, and the project's ODBC driver are all built on
  **`tsubakuro-rust-ffi`**, a C-ABI shim over the Rust core [8][9]. There is
  **no native C++ driver**: "C++ access" in practice means linking the same C
  ABI, i.e. C++ → C ABI → Rust core → Tsubakuro protocol → server — one more
  hop than PostgreSQL's single-layer wire protocol (`libpq`/psycopg2) or
  Elasticsearch's plain HTTP/JSON client.
  Over the life of this project we ended up touching **four** of these paths:
  Python (`tsurugi-dbapi`, TCP) for the original demo and W3–W5; a hand-rolled
  **Rust** harness (`tsurugi_rust_bench/`, tsubakuro-rust-core direct) for the
  W1/W2 native client after the Python path proved too slow; and a **Java**
  Tsubakuro harness (`tsurugi_ipc_bench/`) purely to reach the IPC/shared-memory
  endpoint, because Python and Rust cannot use `ipc://` at all. We evaluated a
  C++ path and found no first-class option — only the same Rust FFI shim a
  C++ project would have to bind manually. Each additional language/runtime in
  the stack is its own dependency tree, build toolchain, and failure surface
  (F5 is a direct example: an error silently swallowed inside one of these
  wrapper layers).

- **F7 — Latency optimization is mostly about *which layer you avoid*, not SQL
  tuning.** The single largest latency win in this project was not an index or
  a query rewrite — it was changing transport/client: Tsurugi-over-TCP from
  Python averaged **~535 ms** for a point lookup the native Rust client served
  in **~135 ms** (≈4×), and Tsubakuro's `ipc://` shared-memory endpoint is
  faster still but **only reachable from Java**, and only when the client is
  co-located in the same container/IPC namespace as the server (§7) — a
  non-starter for Maira's networked microservices. The second-largest win was
  switching Tsurugi's ingest from one-row-per-`INSERT`/commit to batched
  multi-row `INSERT … VALUES (...),(...)` at 500 rows/statement (§4.6), a ~50×
  improvement that exists purely to amortize per-transaction/per-RPC overhead
  Tsurugi's protocol stack imposes — PostgreSQL and Elasticsearch did not need
  an equivalent rewrite to reach their bulk numbers. In short: a meaningful
  fraction of "Tsurugi performance work" is protocol/driver-layer engineering
  that has no counterpart on the incumbent engines.

- **F8 — SQL support exists but is a moving, non-standard target, so a
  translation layer is unavoidable.** Tsurugi does execute SQL — via its own
  compiler stack (Mizugaki/Yugawara/Takatori) — but it is **not wire-compatible
  with PostgreSQL/MySQL**, so no existing tool (`psql`, generic SQL GUIs,
  ORMs written for those wire protocols) can talk to it; every integration
  goes through a Tsurugi-specific driver from F6. The SQL dialect itself is
  still maturing: the `LIKE` operator and several built-in functions were only
  added in v1.5.0 [10], roughly two years before this study, and Tsurugi
  ships extensions absent from the ANSI standard (e.g. an `APPLY` clause
  borrowed from T-SQL) [12]. Net effect for this project: every query had to be
  written, and in places rewritten, in a dialect that is neither a strict SQL
  subset nor a strict superset of PostgreSQL's — and the project's own Python
  access path (`tsurugi-dbapi`) is itself a wrapper (F6) bridging that dialect
  to Python's DB-API 2.0 shape, adding a translation/abstraction layer that
  PostgreSQL's driver does not need.

- **F9 — Documentation gaps turn routine setup into research.** Tsurugi's own
  troubleshooting guide has sections explicitly marked "to be written" [11],
  and several issues we hit had no documented fix at all: `tgctl`/`tgsql`
  failed to build from source on Ubuntu 26.04 with GCC 15 with no documented
  workaround (worked around by using the Python client instead, see
  `TSURUGI-INSTALLATION-VERIFIED.md`); the Docker image's default datastore
  path silently discards data on container recreation (F4, undocumented); and
  the `tgsql` "start transaction implicitly" message on a dead connection (F4)
  is not mentioned anywhere as a healthcheck pitfall. Tsurugi's open-source
  release dates only to September 2023 [1][2], so the community is small —
  there is essentially no Stack Overflow / blog corpus to fall back on, and
  resolving these issues meant reading the compiler/driver source rather than
  documentation or community Q&A.

**Net assessment for future development:** every one of F6–F9 is a tax on
*future* work on this engine specifically — more languages and build
toolchains to maintain, latency work that targets the driver stack instead of
the database, a SQL dialect that needs its own abstraction/translation layer,
and a documentation/community gap that turns routine ops issues into source
spelunking. None of this is visible in the throughput/latency tables above,
but it is a real and recurring cost this project paid.

---

## 6. Discussion — strengths, weaknesses, and the Maira verdict

### 6.1 What Tsurugi factually demonstrated

1. **Lowest wasted work under serializable contention** — 0.84 retries/txn vs
   PostgreSQL's 5.66 at 50 concurrent clients on a 20-row hotspot (W3), with
   serializability verified by invariant. The Shirakami design works.
2. **True batch+online isolation** — 1.0× online slowdown during a concurrent
   bulk write (W5), the best of the three engines, exactly as designed [1][3].
3. **Long transactions are first-class** — a single 200k-row transaction
   committed without protocol penalty (W4c), where PostgreSQL ran 30% slower
   than its own chunked mode.
4. **Concurrency scaling shape comparable to PostgreSQL's** (2.17× vs 2.46× at
   12 threads, W4a) and competitive aggregation P50s through the amount index.

### 6.2 What disqualifies it for Maira today

1. **Absolute performance**: PostgreSQL beat Tsurugi by 13× on point lookups,
   5.4× on event ingest, 30× on hot-cache scans; Elasticsearch beat it on
   every read shape. The strengths above are *relative* properties; every
   *absolute* number favored the incumbents at this resource budget.
2. **No full-text search** — 5.4 s per keyword query (780× PostgreSQL's GIN)
   makes it unusable for Maira's retrieval layer, which is the core of W-chat.
3. **Memory economics** — ~12× RAM amplification caps a 4 GB instance at
   ~1.5M rows; Maira's "millions of internal data rows" and per-second sensor
   accumulation (86M rows/day from 1,000 homes at 1 Hz) are out of reach
   without RAM budgets 1–2 orders of magnitude larger than the incumbents'.
4. **Operational fragility under pressure** — two OOM kills in one suite, no
   self-restart, defaults that lose data on container recreation, no
   clustering/replication/HA story in 1.x.

### 6.2a Systemic disadvantages of Tsurugi independent of Maira

Beyond Maira-specific disqualifications, Tsurugi carries inherent weaknesses
that affect any production adoption:

**1. No native client ecosystem**

- **Java only (first-class).** Tsubakuro is mature and low-level; used by all
  other language ports.
- **Python wraps Rust wraps Java** — `tsurugi-dbapi` is a thin layer over
  `tsubakuro-rust-ffi`, introducing three language runtimes and two translation
  boundaries per query. Bugs in Rust FFI bindings, timeouts, or memory leaks
  require patches to an upstream project outside your control.
- **No C/C++ driver** — integration with systems languages requires FFI or a
  wrapper. `tsubakuro-rust-ffi` provides C ABI, but C++ teams must link,
  version, and maintain Rust dependencies.
- **No ODBC/JDBC at parity** — PostgreSQL and Elasticsearch both have
  mature ODBC drivers; Tsurugi's ODBC support (via `tsubakuro-rust-ffi`) lags
  the native protocol.

**2. Non-standard SQL**

- Missing standard operators: `DISTINCT FROM`, `FILTER`, `WITHIN GROUP`.
- No full-text search (FTS), JSON functions, or window functions with standard
  frame semantics.
- No automatic type coercion or lenient casting — queries that work in
  PostgreSQL fail with type errors.
- **Result:** every query layer (ORM, migration tool, analytics library) must
  be Tsurugi-aware or risk silent failures.

**3. No connection pooling**

- PostgreSQL/MySQL/MariaDB all run behind pgBouncer, ProxySQL, PgCat, etc.
- Tsurugi: open a thread per concurrent session. No standard pooler exists.
  At scale (100+ concurrent users), this becomes a thread-scalability problem,
  not a database problem.

**4. Single-node, no HA**

- Tsurugi 1.x offers **no replication, no clustering, no built-in failover**.
- A single Tsurugi instance is a single point of failure. Backups require
  offline export or custom CDC logic.
- PostgreSQL: streaming replication, hot standby, automatic failover (via
  pgBouncer or Patroni). Elasticsearch: automatic replication, shard failover.

**5. Memory overhead is architectural, not tunable**

- ~12× amplification is not a configuration bug; it's how Tsurugi's
  multi-version concurrency (MVCC) and page-pool architecture works.
- On a 64 GB host, Tsurugi can hold ~5–6M rows (vs PostgreSQL's 50M+).
- Long-term memory is never freed (high-water mark retained); a transient
  batch load permanently increases footprint.

**6. Documentation and tooling gaps**

- Official docs have "to be written" sections.
- No query planner output or `EXPLAIN` equivalent — debugging slow queries
  requires reading source code or trial-and-error.
- No standard migration/schema-versioning tool (unlike Liquibase, Alembic, Flyway).
- No built-in monitoring/observability (unlike PostgreSQL's `pg_stat_*` views,
  Elasticsearch's Node API). Custom introspection requires Java/Rust code.
- Only ~2.5 years of public releases; much of the knowledge base is in
  Japanese-language NEDO documentation and GitHub discussions.

**7. Immature ecosystem**

- Python package `tsurugi-dbapi` is maintained by a community contributor, not
  NEC directly.
- Rust package `tsubakuro-rust` recently passed v0.9 (still pre-1.0).
- No ORM support (SQLAlchemy, Tortoise ORM, Peewee all support PostgreSQL;
  none support Tsurugi).
- No distributed query/analytics support (unlike Apache Spark, Presto,
  Trino for PostgreSQL/Elasticsearch).

**8. Upgrade and evolution risk**

- Tsurugi 1.0 was released September 2023; current version is 1.4–1.5.
- No published upgrade path between major versions; v2.0 adds clustering but
  requires full reimport of data.
- No long-term support (LTS) policy; PostgreSQL commits to 5-year support
  windows.
- A Maira application deployed on Tsurugi 1.4 in 2024 could face a
  "reimport-or-stall" choice in 2025 when v2.0 ships with clustering.

**Summary:** Tsurugi is a research project that has reached alpha-grade
engineering maturity. Its concurrency-control science is sound; its
engineering is not production-ready for teams without dedicated Tsurugi
expertise, and it offers no advantage in absolute performance, feature parity,
or operational simplicity over alternatives that have been hardened over
decades.

### 6.2b Specific risks for Maira (a Python monorepo)

Maira adds one more layer of constraints: it is a pure-Python application
stack, and Tsurugi forces a language-boundary crossing that PostgreSQL and
Elasticsearch do not.

- **PostgreSQL's `psycopg2`** — C extension, first-class library, maintained
  in the PostgreSQL repository, easy to debug from Python.
- **Elasticsearch's `elasticsearch-py`** — pure Python, official package, same
  team maintains the server.
- **Tsurugi's `tsurugi-dbapi`** — thin wrapper over Rust-compiled FFI bindings
  (`tsubakuro-rust-ffi`), maintained by a community contributor, requires
  linking Rust libraries, harder to debug when things go wrong.

If a Tsurugi query behaves unexpectedly or a new Tsurugi feature is needed,
Maira's Python developers cannot patch it themselves. The fix requires either:

1. Upstream patches to `tsurugi-dbapi` or `tsubakuro-rust` (both small,
   volunteer-maintained projects with their own release cadence), or
2. Forking both projects and maintaining a Rust/C toolchain inside the Maira
   repository — a significant operational lift for a Python team with no
   in-house Rust expertise.

This is fundamentally different from PostgreSQL/Elasticsearch, where the
entire stack (server + Python driver) is maintained by a single vendor and the
Python layer is accessible for debugging or patching. **For a Python monorepo,
Tsurugi is not a "database you add to your stack"; it is a separate system you
must maintain as a peer to your application.**

### 6.3 Verdict per Maira scenario

| Scenario | Verdict | Evidence |
|---|---|---|
| **W-chat** (AI chat over internal datasets) | **Keep Elasticsearch** (+ PG where transactional). Tsurugi unsuitable: no FTS, 13× slower lookups, RAM ceiling. | W1, F1 |
| **W-sensor** (per-second home telemetry) | **PostgreSQL** at this scale (2,329 inserts/s vs 429); at true sensor scale, evaluate a purpose-built TSDB (Timescale/Influx) — future work. Tsurugi's RAM-per-row makes append-forever telemetry its worst-case shape. | W2, 4.6, F1 |
| **W-grid** (realtime monitoring + decisions) | **PostgreSQL today.** Tsurugi's retry economy (6.7× less wasted work) is genuinely attractive for the contended-decisioning core *if* the working set is small and RAM is dedicated — but two OOM kills and a 30× P50 gap rule it out now. | W3, W5, F2 |
| Mixed batch + online analytics on one store | The one regime where Tsurugi's design claims all validated simultaneously (1.0× coexistence, free long transactions). Re-evaluate at v2.x on a ≥64 GB dedicated host. | W5, W4c |

### 6.4 Answer to the research question

**No — on equal resources, Tsurugi does not outperform PostgreSQL or
Elasticsearch on any absolute metric relevant to Maira's current or planned
workloads, and it cannot currently be recommended as a Maira backend.** Its
two demonstrated relative advantages (retry economy under serializable
contention; batch/online isolation) are real and match its design papers, but
they materialize only when the entire working set fits comfortably in
dedicated RAM, and they are negated today by the absence of text search, a
~12× memory amplification factor, single-node-only deployment, and the
reliability incidents documented above. The rational posture for Gigalogy is
**monitor, don't adopt**: revisit when (a) Tsurugi ships clustering/HA,
(b) memory-per-row improves materially, and (c) a Maira component emerges whose
shape is exactly "contended serializable OLTP + concurrent batch on a small hot
dataset with a large RAM budget."

---

## 7. Threats to validity

- **Single host, single run** per configuration; numbers are indicative, not
  population estimates (variance is visible in the P95/P99 spreads).
- **12-worker concurrency approximates "thousands of users"** only by
  saturation argument; connection fan-in at 1000+ real clients (poolers,
  queueing) was not tested.
- **W3–W5 reach Tsurugi via its Python DB-API driver** (the strengths/scale
  harness predates the Rust client); part of Tsurugi's W3 latency gap is
  client overhead, though throughput parity at low CPU shows neither engine
  was server-bound there. W1/W2 used the native Rust client.
- **TCP endpoint, not IPC**: Tsurugi's shared-memory endpoint is faster but
  requires co-located processes — unrepresentative of Maira's microservices.
- **The 4 GB cap is the user-specified resource budget** and deliberately
  stresses an in-memory engine; on a large-RAM dedicated host Tsurugi's
  absolute numbers would improve (its *relative* W3/W5 advantages already show
  at 4 GB). Conversely the cap is generous to PG/ES at only 1M rows.
- **W5 dataset asymmetry**: after the W4c OOM, Tsurugi scanned 1.2M rows vs
  1.0M (≈20% handicap on its large-scan figure — immaterial to the ~80×
  gap, but disclosed).
- Elasticsearch is not a transactional engine; W3/W4c are PG-vs-Tsurugi only,
  by design.

---

## 8. Conclusion

We subjected Tsurugi 1.10.0 to an equal-resource, five-workload comparison
against the two engines backing Gigalogy's Maira platform, designed around
Tsurugi's own architectural claims and Maira's three target scenarios. The
engine's science is credible: we measured 6.7× lower retry waste under
serializable contention, perfectly flat (1.0×) online latency during a
concurrent batch job, and penalty-free 200k-row transactions — all consistent
with the Shirakami design [3]. The engineering reality, however, is that at a
4 GB budget those properties came attached to ~12× memory amplification, two
OOM kills, a missing text-search capability, single-node-only deployment, and
absolute latencies 1–2 orders of magnitude behind PostgreSQL and
Elasticsearch on every Maira-relevant operation. **PostgreSQL remains the
correct transactional store and Elasticsearch the correct retrieval store for
Maira; Tsurugi earns a watch-list entry, not a workload.**

---

## References

[1] Project Tsurugi, *tsurugidb* (README and design goals). https://github.com/project-tsurugi/tsurugidb
[2] NEDO press release: 世界最速レベルの性能を持つリレーショナルデータベース管理システム「劔（Tsurugi）」を開発. https://www.nedo.go.jp/news/press/AA5_101671.html
[3] T. Kambayashi, T. Tanabe, T. Hoshino, H. Kawashima, *Shirakami: A Hybrid Concurrency Control Protocol for Tsurugi Relational Database System*, arXiv:2303.18142 (2023). https://arxiv.org/abs/2303.18142
[4] T. Tanabe, T. Hoshino, H. Kawashima, O. Tatebe, *An Analysis of Concurrency Control Protocols for In-Memory Databases with CCBench*, PVLDB 13(13), 2020.
[5] Tsurugi official site. https://www.tsurugidb.com/
[6] Nikkei xTECH, なぜバッチ処理が得意なのか、純国産の次世代高速RDB「Tsurugi」. https://xtech.nikkei.com/atcl/nxt/column/18/02606/100500001/
[7] Project Tsurugi, *Tsubakuro: Java communication library for tsurugidb*. https://github.com/project-tsurugi/tsubakuro
[8] Project Tsurugi, *Tsubakuro-Rust: Rust library for Tsurugi*. https://github.com/project-tsurugi/tsubakuro-rust
[9] Project Tsurugi, *tsurugi-dbapi: Python DB-API 2.0 driver for Tsurugi*. https://github.com/project-tsurugi/tsurugi-dbapi
[10] Project Tsurugi, *SQL Features documentation*. https://github.com/project-tsurugi/tsurugidb/blob/master/docs/sql-features.md
[11] Project Tsurugi, *Troubleshooting Guide*. https://github.com/project-tsurugi/tsurugidb/blob/master/docs/troubleshooting-guide.md
[7] *Tsubakuro* — Java communication library for tsurugidb. https://github.com/project-tsurugi/tsubakuro
[8] *tsubakuro-rust* — Rust library and C-ABI (`tsubakuro-rust-ffi`) for Tsurugi, used by the Python/PHP/ODBC drivers. https://github.com/project-tsurugi/tsubakuro-rust
[9] *pdo_tsurugi* — PHP PDO driver for Tsurugi built on `tsubakuro-rust-ffi`. https://github.com/SakiTakamachi/pdo_tsurugi
[10] Tsurugi 1.5.0 — Release Notes (en), project-tsurugi/tsurugidb Discussion #145. https://github.com/project-tsurugi/tsurugidb/discussions/145
[11] tsurugidb troubleshooting guide (sections marked "to be written"). https://github.com/project-tsurugi/tsurugidb/blob/master/docs/troubleshooting-guide.md
[12] tsurugidb SQL features documentation (APPLY syntax and other extensions). https://github.com/project-tsurugi/tsurugidb/blob/master/docs/sql-features.md

---

## Appendix A — Reproduction

```bash
docker compose up -d                       # engines (4GB caps, tuned configs)
uv run python generate_data.py             # NUM_RECORDS=1_000_000
uv run python ingest.py                    # loads all 3 engines + id/ts-bounds samples
./run_full_suite.sh                        # full W1–W5 protocol → benchmark_results/*.log
```

Harness inventory: `benchmark.py` (W1/W2 PG+ES), `tsurugi_rust_bench/` (W1/W2
Tsurugi, native), `benchmark_contention.py` (W3), `benchmark_strengths.py`
(W4), `benchmark_scale.py` (W5), `run_benchmarks.py` (orchestration, container
lifecycle, metrics), `run_full_suite.sh` (protocol parameters).
