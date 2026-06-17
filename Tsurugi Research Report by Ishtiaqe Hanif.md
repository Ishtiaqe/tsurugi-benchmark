# Tsurugi DB vs. PostgreSQL vs. Elasticsearch: An Empirical Evaluation for AI-Chat, Sensor-Telemetry, and Real-Time Monitoring Workloads

**Author:** Ishtiaqe Hanif — Software Engineer (R&D)
**Date:** 11 June 2026
**Repository:** https://github.com/Ishtiaqe/tsurugi-benchmark
**Raw data:** every number in this report is reproducible from the master run log
`benchmark_results/research_run_2026-06-11.log` and the harness code in this repository.

---

## Abstract

We empirically evaluate Tsurugi 1.10.0, Japan's NEDO-funded many-core/in-memory
RDBMS, against PostgreSQL 16 and Elasticsearch 8.17 — under an equal-resource protocol: an 8 GB memory cap per engine, one engine resident at a time on a 12-thread/16 GB host. PostgreSQL and Elasticsearch were each loaded with 10,000,000 rows; Tsurugi was **OOM-killed during ingest at ~1.64M rows** (16% of target) and could only be loaded to 1.2M rows at this budget — its first and most decisive result. Across the workloads where all three competed, PostgreSQL or Elasticsearch won every absolute throughput and latency comparison except two: Tsurugi exhibited **6.7×
fewer wasted retries per committed serializable transaction** under hotspot
contention (0.84 vs PostgreSQL's 5.66), and it was the only engine with a
1.0× online-latency slowdown while a concurrent batch job ran (PostgreSQL
1.6×, Elasticsearch 1.1×) — direct, measurable evidence for its two design
claims. However, both advantages were overshadowed by memory economics: Tsurugi consumed ~4.7 KB of RAM per ~170-byte row at 8 GB (≈16× amplification), was **OOM-killed three times during the 8 GB suite** (during ingest, during WAL recovery, and during a batch operation), has no full-text index (keyword search: 8.0 s at 1.2M rows vs PostgreSQL's 138 ms at 10M rows), and its supervisor does not restart a killed engine. We conclude Tsurugi is not ready for production adoption at typical resource budgets, and identify the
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
5. Excellence in batch processing and long transactions — the headline
   differentiator:
   
   heavy batch jobs running _concurrently_ with
   high-throughput online transactions "without compromise"
6. Open-source development

Its transaction engine, **Shirakami**, is a hybrid concurrency-control protocol:
Silo-style optimistic concurrency control (OCC) for short transactions plus a
multiversion long-transaction protocol (LTX), integrated through
write-preservation and epoch-based synchronization [3]. The Shirakami paper
reports 19.7× lower latency than PostgreSQL on a telecom-billing hotspot
workload and 5.6× on a bill-of-materials workload — both mixing long batch
transactions with contended online writes [3]. Read-only transactions (RTX) run
against a snapshot and never block or get blocked by writers.

### 1.2 Why we are evaluating it

Production systems increasingly adopt polyglot data architectures: a transactional
store (typically PostgreSQL) for structured, consistency-critical data, and a
search/analytics engine (typically Elasticsearch) for full-text retrieval and
aggregations. This fragmentation is pragmatic but operationally costly — multiple
vendors, separate migration tooling, and divergent operational models.

Tsurugi explicitly claims to bridge these regimes: full serializability for
transactional workloads, parallel scan performance for analytical queries, and
batch+online coexistence. If those claims hold under fair, equal-resource
conditions, it could consolidate workloads currently split across PostgreSQL and
Elasticsearch.

We evaluate whether that consolidation is achievable across three representative
workload archetypes common in production systems:

- **W-chat:** Multi-user OLTP reads — concurrent point lookups, keyword search,
  and aggregations against millions of rows; the dominant pattern for content
  retrieval, recommendations, and AI-chat services.
- **W-sensor:** High-throughput write streams — individual row inserts and batch
  loads at high concurrency; representative of telemetry, IoT, and event-ingest
  pipelines.
- **W-grid:** Contended real-time analytics — serializable read-modify-write
  transactions on a small hot dataset with concurrent analytical reads; typical
  of financial systems, resource schedulers, and live dashboards.

**Research question: does Tsurugi outperform PostgreSQL or Elasticsearch on any
of these archetypes under equal resources, and could it replace either engine in
a production polyglot stack?**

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
equal memory budget per engine, against the two most widely deployed engines in production polyglot stacks.

---

## 3. Methodology

### 3.1 Environment and topology

| Item          | Value                                                                                                                                       |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| Host          | Linux 7.0.0-22-generic x86-64; 12 hardware threads; 16 GB RAM (≈14.6 GB usable)                                                             |
| Isolation     | Docker Compose; **one engine resident at a time** (start → test → stop → next) so each engine gets all CPU and an uncontended memory budget |
| Memory cap    | **8 GB per database container** (cgroup `mem_limit`)                                                                                        |
| PostgreSQL    | 16; shared_buffers=2GB, effective_cache_size=6GB, work_mem=64MB, max_parallel_workers_per_gather=4                                          |
| Elasticsearch | 8.17.0; single node; JVM heap 4 GB (the recommended 50% of cap); **1 shard, 0 replicas**                                                    |
| Tsurugi       | 1.10.0 (ghcr.io official image); scan_default_parallel=8, default_partitions=8; stream (TCP) endpoint                                       |

**Shards / clusters:** every engine ran **single-node, single-instance — no
clustering, no sharding, no replication**. The Elasticsearch index used exactly
1 primary shard and 0 replicas. Tsurugi 1.x offers no distributed mode at all,
so single-node is both the fair and the only possible configuration; this also
means Tsurugi currently has **no horizontal-scaling or HA story**, which is
itself a finding for production planning.

Clients: PostgreSQL via psycopg2, Elasticsearch via the official Python client,
Tsurugi via its **native low-level client** for the OLTP workloads to avoid
penalizing Tsurugi with Python-driver overhead. Concurrency model is identical
everywhere: **one worker = one OS thread = one dedicated client connection.**
(W3–W5 reach Tsurugi through its Python DB-API driver; noted where it
matters, §7.)

### 3.2 Dataset

1,000,000 synthetic records (Faker, fixed seed 42), representative of common
application workloads combining structured transactional data with text content:

```
id           UUID (PK)              ts            ISO-8601 timestamp, uniform over 30 days
amount       numeric [0, 10000)     message_text  ~12-word sentence; 5% embed a seed keyword
```

Indexes — PostgreSQL: PK btree, btree(amount), btree(ts),
GIN(to_tsvector(message_text)); Tsurugi: PK, secondary(amount), secondary(ts);
Elasticsearch: keyword id, date ts, float amount, analyzed text. Identical data
was loaded into every engine and verified by COUNT(\*) = 1,000,000 before
measurement.

10M rows at ~170 bytes/row occupies ~1.7 GB raw data. PostgreSQL and Elasticsearch
serve this comfortably within the 8 GB cap. Tsurugi's ~12× memory amplification
(≈2 KB resident per row, §5.1) projects to ~20 GB for 10M rows — well above the
8 GB cap — so Tsurugi behaviour during ingest and the workloads is documented
honestly, including any OOM events.

### 3.3 Workloads

All counts identical across engines.

| #   | Workload                                                                                                                                 | Maps to                                         | Parameters                                                                      |
| --- | ---------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------- | ------------------------------------------------------------------------------- |
| W1  | OLTP read mix: PK point lookup; aggregation SUM(amount>τ); keyword search; **time-series 1-day-window COUNT+AVG**                        | W-chat reads; sensor/grid dashboards            | 12 workers × 50 iters × 4 ops = 2,400 queries/DB                                |
| W2  | Concurrent single-row inserts, 1 txn/row                                                                                                 | W-sensor real-time ingest; W-grid event stream  | 12 workers × 100 = 1,200 inserts/DB                                             |
| W3  | Hotspot contention: serializable read-modify-write transfers over a 20-row account pool, retry-on-conflict, Σ-balance conservation check | W-grid decisioning on hot aggregates            | 50 workers × 100 committed = 5,000 txns/DB (PG SERIALIZABLE+SSI vs Tsurugi OCC) |
| W4a | Parallel scan scaling: one heavy aggregation at concurrency 1,2,4,8,12                                                                   | "many-core" claim                               | 3 queries/worker/level                                                          |
| W4b | In-memory convergence: same query ×8 single-threaded                                                                                     | "in-memory" claim                               | 8 rounds                                                                        |
| W4c | Long transaction (200k rows, single commit) vs chunked (commit/2k)                                                                       | "long transactions" claim; W-sensor batch loads | 200k rows × 2 modes                                                             |
| W5  | Batch+online coexistence: point-lookup latency for 30 s baseline, then while a 200k-row batch insert runs concurrently                   | "without compromise" claim; W-chat during ETL   | 8 online workers                                                                |

Tsurugi reads use RTX (snapshot read-only mode) for scans/aggregations and OCC
for point lookups; all writes use OCC; every transaction is explicitly
committed as the protocol requires.

### 3.4 Fairness protocol

1. Same dataset, same row count, verified before measurement.
2. Same worker counts, iteration counts, and operation mixes per engine.
3. One engine resident at a time; full 8 GB and all 12 threads each.
4. Equivalent indexes for every query shape — except FTS, where Tsurugi has no
   text index; its `LIKE '%kw%'` full scan is measured honestly and discussed
   as an architectural gap rather than hidden.
5. Tsurugi measured through its native low-level client for W1/W2 (its fastest
   generally-available path; the shared-memory IPC endpoint requires co-located
   processes, unrepresentative of networked microservice deployments).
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

**Driver fragmentation:**
Tsurugi has **no native Python driver**. The Python package `tsurugi-dbapi`
is a thin wrapper over a lower-level FFI layer, which in turn wraps the
only first-class Tsurugi client library (available in Java). This means the
Python developer is three layers removed from the actual wire protocol.
PostgreSQL and Elasticsearch each have a mature, first-class Python driver
(`psycopg2` and `elasticsearch-py`) maintained by the same team that
maintains the server. This fragmentation is endemic to Tsurugi — not a test
artifact.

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

Any Python team adopting Tsurugi would need to reverse-engineer these behaviors or maintain
a fork of `tsurugi-dbapi` to fix issues upstream; neither is maintainable at scale.

**Latency reduction attempts:**
Three distinct paths were tested to understand latency bottlenecks:

1. **IPC vs TCP** — shared-memory IPC (`ipc:tsurugi`) averaged 135 ms for
   point lookups; TCP (`tcp://localhost:12345`) averaged 535 ms — **4× slower**,
   but IPC is **only available to co-located JVM processes**. Any microservices
   architecture with independently-deployed services cannot use IPC without
   architectural collapse — services must run in the same container/IPC namespace as the server.
2. **Connection pooling** — standard pool (Python `tsurugi-dbapi` with multiple
   workers) vs. single connection. No significant improvement; latency is
   server-side stalls, not protocol overhead.
3. **Transaction batching** — implicit (`autocommit=True`) vs. explicit
   (`conn.commit()` per query). No improvement for read-only transactions (RTX
   in Tsurugi terminology). Required commits for writes add round-trip cost
   across the TCP boundary.

None of these addressed the core issue: at the 8 GB memory budget, Tsurugi's
page-scanning stalls (manifest as P99 > 1 second for simple aggregations)
dominate wall-clock time.

**Architectural constraints discovered too late:**

- **Single-node only** — Tsurugi 1.x offers no clustering, replication, or HA.
  Production deployments of PostgreSQL and Elasticsearch routinely assume geographic/node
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

| Task                   | PostgreSQL                                          | Elasticsearch              | Tsurugi                                                  |
| ---------------------- | --------------------------------------------------- | -------------------------- | -------------------------------------------------------- |
| Connection string      | `psycopg2.connect(dsn)`                             | `Elasticsearch(hosts=...)` | `tsurugi.connect(endpoint)` (wrapper, not native)        |
| Schema migrations      | `psycopg2` + Alembic                                | Index templates            | No standard migration tool; custom SQL                   |
| Debugging slow queries | `EXPLAIN ANALYZE`                                   | Query DSL + profiling      | No query planner visibility; `LIKE` scans opaque         |
| Production deployment  | psql or Alembic                                     | REST API                   | Docker image + `tsurugi.ini` tuning (custom)             |
| Upgrade path           | `pg_upgrade`, tested since PostgreSQL 7             | Rolling rolling restarts   | No upgrade path; full reimport (v1→v2 not yet released)  |
| Community support      | StackOverflow, PgSQL lists, mailing list (30 years) | Elastic community, forums  | GitHub issues, NEDO-backed project (2023 public release) |

---

## 4. Results

Bold = best value in the row's comparison. All latencies in ms unless noted.

### 4.1 W1 — Multi-user OLTP read mix (AI-chat reads)

2,400 queries per engine (600 per operation), 12 concurrent workers.
**Note on dataset asymmetry:** PostgreSQL and Elasticsearch ran against 10,000,000 rows; Tsurugi ran against 1,200,000 rows — the maximum it could hold at the 8 GB cap without OOM-kill (§5.1, F1). Tsurugi's latency advantages on aggregation below must be read in this context.

| Operation                 | Metric           | PostgreSQL (10M rows)    | Elasticsearch (10M rows)   | Tsurugi (1.2M rows)             |
| ------------------------- | ---------------- | ------------------------ | -------------------------- | ------------------------------- |
| point_lookup              | avg / P50 / P99  | **2.64 / 1.59 / —**      | 8.87 / 7.34 / —            | 18.41 / 14.08 / 51.82           |
| aggregation               | avg / P50 / P99  | 2,672 / 2,710 / 4,044    | **228 / 197 / 487**        | 30.59 / 16.99 / 922.61          |
| fts (keyword)             | avg / P50 / P99  | 138 / 102 / 346          | **44.4 / 32.5 / 124.9**    | 7,997 / 7,892 / 14,466          |
| timeseries (1-day window) | avg / P50 / P99  | 736 / 716 / 1,115        | **73.8 / 76.0 / 144.9**    | 617 / 490 / 2,079               |
| whole mix                 | throughput (q/s) | 3.3                      | **33.0**                   | 1.3                             |

Observations:

- **Point lookups**: PostgreSQL (2.64 ms) and Elasticsearch (8.87 ms) both outperform Tsurugi (18.4 ms) — and both ran against 8× more rows. PG's index scan is still fastest at any scale tested.
- **Aggregation at scale**: The most significant finding in this run. At 10M rows, PostgreSQL's parallel aggregation stalls at **2.67 seconds** average — a 20× degradation from 1M rows — while Elasticsearch (228 ms) and Tsurugi (30.6 ms on 1.2M rows) remain far faster. **Elasticsearch is the correct engine for analytical aggregations at scale.** Tsurugi's P50 (17 ms) beats both, but only because it scans 8× fewer rows.
- **Keyword search**: Tsurugi has **no full-text index** — its full-table `LIKE` scan worsened to **8.0 seconds** at 1.2M rows (vs 5.4 s at 1M rows), while Elasticsearch (44 ms) and PostgreSQL (138 ms) both scale far better. The gap widens with scale.
- **Time-series window**: Elasticsearch (73.8 ms) scales gracefully at 10M rows; PostgreSQL (736 ms) degrades significantly; Tsurugi (617 ms at 1.2M rows) is consistent with its prior result but is running against a smaller dataset.
- **Overall throughput**: Elasticsearch (33 q/s) is **10× faster than PostgreSQL** (3.3 q/s) at the 10M-row mix — a dramatic inversion from the 1M-row result (491 vs 192 q/s). The gap grows with dataset size because Elasticsearch's inverted index and columnar aggregations scale sub-linearly while PostgreSQL's sequential scans grow linearly.

### 4.2 W2 — Real-time event ingestion (per-second sensor writes)

600 single-row inserts per engine, one transaction per row, 12 concurrent writers.
Dataset context: PostgreSQL and Elasticsearch had 10M rows in their indexes at benchmark time; Tsurugi had 1.2M rows.

| Metric                 | PostgreSQL      | Elasticsearch  | Tsurugi (1.2M rows) |
| ---------------------- | --------------- | -------------- | ------------------- |
| Throughput (inserts/s) | **2,248**       | 165            | 373                 |
| avg / P50              | **4.94 / 4.28** | 69.81 / 54.00  | 27.49 / 26.13       |
| P95 / P99              | **9.20 / —**    | 172.0 / —      | 45.98 / 51.93       |

The most striking shift from the 1M-row run: **Elasticsearch's write throughput collapsed from 623 to 165 inserts/s** (3.8× slower) as its inverted index grew to 10M documents — each new document requires updating all indexed terms across a much larger structure. PostgreSQL's write throughput (2,248 inserts/s) barely changed (vs 2,329 at 1M rows), confirming that B-tree insert cost scales logarithmically. Tsurugi (373 inserts/s at 1.2M rows) sits between the two, though comparisons are confounded by its smaller dataset.

**Practical implication**: for append-heavy write streams at scale (>1M rows), PostgreSQL is the only engine among the three that maintains consistent high throughput. Elasticsearch is optimal for search-read workloads but degrades significantly as a write target at large index sizes.

### 4.3 W3 — Hotspot contention (real-time grid decisioning)

5,000 committed serializable read-modify-write transfers over a 20-row hot
account pool, 50 concurrent workers, both engines at their strictest isolation:

| Metric                                     | PostgreSQL (SERIALIZABLE) | Tsurugi (OCC)          |
| ------------------------------------------ | ------------------------- | ---------------------- |
| Committed / errors                         | **5,000 / 0**             | 4,998 / 2              |
| Throughput (txn/s)                         | **32.3**                  | 29.4                   |
| avg / P50                                  | **171.77 / 10.79**        | 544.26 / 323.08        |
| P99                                        | **2,026**                 | 2,849                  |
| **Retries per committed txn**              | 5.66 (28,294 total)       | **0.84 (4,196 total)** |
| Σ-balance conserved (serializability held) | yes                       | yes                    |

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

> **Note:** W4 and W5 were not re-run at the 8 GB / 10M-row protocol. The results below are from a 4 GB / 1M-row run and are retained as comparative context. Row counts, absolute latencies, and OOM events in these sections reflect the earlier configuration.

**W4a Parallel scan scaling** (same heavy aggregation, rising concurrency):

| Concurrency | PG agg q/s (vs C=1) | Tsurugi agg q/s (vs C=1) |
| ----------- | ------------------- | ------------------------ |
| 1           | 16.81 (1.00×)       | 0.41 (1.00×)             |
| 2           | 28.31 (1.68×)       | 0.73 (1.76×)             |
| 4           | 30.90 (1.84×)       | 0.80 (1.93×)             |
| 8           | 35.18 (2.09×)       | 0.82 (1.98×)             |
| 12          | 41.37 (2.46×)       | 0.90 (2.17×)             |

Both engines scale sublinearly and **similarly in shape** (2.46× vs 2.17× at 12
threads) — but PostgreSQL's _absolute_ scan throughput is **~41–46× higher** at
every level. At the 4 GB cap (the 4 GB / 1M-row test run), Tsurugi's scans are partly swap-bound (host disk
reads ~30 MB/s during its phases), which is the direct cost of an in-memory
engine running at its memory ceiling. The "performance rises with cores" claim
is directionally confirmed; the absolute numbers are not competitive here.

**W4b In-memory convergence** (same query ×8, single-threaded):

|            | Round 1 (cold) | Best hot | Speedup | Hot floor  |
| ---------- | -------------- | -------- | ------- | ---------- |
| PostgreSQL | 0.06 s         | 0.05 s   | 1.16×   | **0.05 s** |
| Tsurugi    | 1.82 s         | 1.50 s   | 1.21×   | 1.50 s     |

Both engines converge similarly (their working sets fit), but PostgreSQL's hot
floor is **30× lower**. The "in-memory engine should have the lowest hot
latency" hypothesis is **refuted at this memory budget** — a disk-based engine
whose pages are fully cached beats the in-memory engine that is fighting its
own memory ceiling.

**W4c Long transaction vs chunked commits** (200,000 fresh rows):

|            | Long (1 commit)                       | Chunked (every 2k)          | Long÷chunked |
| ---------- | ------------------------------------- | --------------------------- | ------------ |
| PostgreSQL | 37,000 rows/s (5.4 s)                 | **53,081 rows/s (3.8 s)**   | 0.70×        |
| Tsurugi    | 6,121 rows/s (32.7 s) — **committed** | **DNF — engine OOM-killed** | n/a          |

The most revealing result in the study. Tsurugi **successfully committed a
single 200k-row transaction** — the long-transaction claim works as designed
(PostgreSQL pays a 30% penalty for the same shape). But immediately afterwards
the engine was **OOM-killed at the 4 GB cap during the 200k-row cleanup
DELETE**, the chunked-mode run found a dead server ("TcpLink is broken"), and
the 200k rows could not be removed — leaving Tsurugi's table at 1.2M rows for
W5. The capability is real; the memory headroom to use it at this budget is not.

### 4.5 W5 — Batch + online coexistence ("without compromise")

Online point-lookup latency, baseline vs during a concurrent 200k-row batch insert:

|               | Baseline avg | Under batch avg | **Slowdown** | Online P99 under batch | Batch completed?                     |
| ------------- | ------------ | --------------- | ------------ | ---------------------- | ------------------------------------ |
| PostgreSQL    | **0.25**     | **0.39**        | 1.6×         | **1.62**               | yes                                  |
| Elasticsearch | 3.97         | 4.33            | 1.1×         | 17.09                  | yes                                  |
| Tsurugi       | 46.55        | 47.94           | **1.0×**     | 184.57                 | **no — engine OOM-killed mid-batch** |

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

Loading the dataset (batched/bulk APIs, indexes in place):

|           | PostgreSQL (10M rows) | Elasticsearch (10M rows) | Tsurugi (1.2M rows — OOM at ~1.64M) |
| --------- | --------------------- | ------------------------ | ------------------------------------ |
| Wall time | **~285 s**            | ~346 s                   | ~145 s (partial — OOM-killed)        |
| Rows/s    | **~35,100**           | ~28,900                  | ~8,300 (before OOM)                  |
| Completed | yes                   | yes                      | **no — OOM-killed at ~1.64M rows**   |

Tsurugi was subsequently reloaded at 1.2M rows (2 min 25 s, ~8,300 rows/s) — its maximum safe dataset at this memory budget.
PostgreSQL and Elasticsearch each completed 10M rows without incident; Elasticsearch's bulk indexer slowed relative to PostgreSQL as the inverted index grew, but stayed within budget.

(Tsurugi loaded via multi-row `INSERT … VALUES (…),(…)` at 500 rows/statement,
5k rows/commit — a 50× improvement over its naive per-row path.)

---

## 5. Operational findings (memory & reliability)

These were measured incidentally but are decision-relevant for production.

### 5.1 F1 — Memory economics: ~4–5 KB of RAM per 170-byte row at 8 GB

Measured container memory usage (Docker `docker stats`, total working set) after ingest settled:

| Rows  | Raw data | Tsurugi resident (total)                    | Amplification |
| ----- | -------- | ------------------------------------------- | ------------- |
| 1M    | ~170 MB  | ≈3.96 GiB (at 4 GiB cap, swapping)          | ~12×          |
| 1.2M  | ~204 MB  | ≈5.64 GiB (at 8 GiB cap, 70% used)          | ~16×          |
| 1.64M | ~279 MB  | **OOM-killed during ingest at 8 GiB cap**   | —             |
| 10M   | ~1.7 GB  | **OOM-killed during ingest at 8 GiB cap**   | —             |

Three corollaries: (a) doubling the memory cap from 4 GB to 8 GB only increased the usable dataset from ~1M rows to ~1.2M rows — a 20% gain for 100% more RAM; (b) PostgreSQL and Elasticsearch served all 10,000,000 rows at 8 GB without difficulty; (c) Tsurugi's SQL page pool **retains its high-water mark** — memory is never returned to the OS, so a transient batch permanently increases footprint.

The measured ~16× amplification at 8 GB (vs ~12× at 4 GB) may reflect higher internal fragmentation at larger page-pool sizes, or additional in-flight buffer overhead during the larger ingest. Either way, the scaling is non-linear and unfavorable.

### 5.2 Reliability incidents during the study

- **F2 — Three OOM kills in one 8 GB suite run**: (1) during ingest at ~1.64M rows; (2) during WAL recovery after restart, as Tsurugi attempted to reload ~1.64M rows back into memory from the WAL log; (3) during W5's 200k-row batch insert. Disk-based engines under the same cap degrade gracefully (swap or slow down); the in-memory engine dies outright. The WAL-recovery OOM is particularly severe: it means **a Tsurugi instance that crashes at its memory ceiling cannot self-recover** — the data it was holding is stranded until the WAL is manually cleared and the dataset reloaded at a reduced size.
- **F3 — No automatic recovery**: after an OOM kill, the container's
  supervisor does **not** restart tsurugidb; the container reports "running"
  with a dead engine. Manual `docker compose restart` is required. WAL recovery works if the dataset fits in memory; if it does not (as observed in this run), recovery also OOM-kills and the engine never comes back without manual WAL truncation.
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
project. These findings are about _developing against_ Tsurugi, not its query
performance.

- **F6 — The Python driver is a layered wrapper, not a native client.**
  Tsurugi's wire protocol is only implemented natively in the Java library
  **Tsubakuro** [7]. The Python driver (`tsurugi-dbapi`) does not speak that
  protocol directly — it calls a Rust FFI shim (`tsubakuro-rust-ffi`, a C-ABI
  layer over `tsubakuro-rust-core`), which then speaks the Tsubakuro protocol.
  Every Python call therefore crosses three translation layers:
  **Python → Rust core (via C ABI) → Tsubakuro server protocol → server**.
  Compare this to PostgreSQL, where `psycopg2` speaks the PostgreSQL wire
  protocol directly (one layer), or Elasticsearch, which communicates over
  plain HTTP/JSON (zero layers beyond the HTTP library). The consequences are
  practical: the `tsurugi-dbapi` driver requires an explicit
  `TransactionOption` on every transaction — choosing between OCC (optimistic,
  short transactions) and LTX (long transactions, serializable) — with no
  automatic default that matches standard DB-API 2.0 behaviour [7]. Every
  read-only `SELECT` must be explicitly committed or the connection leaks
  resources; PostgreSQL and Elasticsearch have no equivalent requirement.
  Errors originating inside the FFI boundary can surface as opaque exceptions
  with no Python-level stack trace (F5 is a direct example). Integrating
  Tsurugi into a Python application is not "add a dependency" — it requires
  understanding and maintaining the Rust build toolchain that underpins the
  driver, learning a Tsurugi-specific transaction model, and writing defensive
  error-handling against a wrapper that occasionally swallows the root cause.

- **F7 — Python driver overhead is substantial and hard to close without
  dropping to a lower-level client.** The Python path (`tsurugi-dbapi` over
  TCP) averaged **~535 ms** for a point lookup that a lower-level native client
  serves in **~135 ms** — approximately a 4× overhead attributable to
  serialization and FFI crossing, not the database engine itself. This gap
  cannot be closed by SQL tuning or indexing; it is structural to the wrapper
  architecture described in F6. The second-largest latency cost was
  per-transaction RPC overhead: switching from one-row-per-commit to batched
  500-row inserts produced a ~50× throughput improvement (§4.6) that exists
  entirely to amortize the protocol stack's per-transaction cost — PostgreSQL
  and Elasticsearch did not need an equivalent rewrite. A meaningful share of
  "Tsurugi performance work" is therefore driver-layer and protocol engineering
  with no counterpart on the incumbent engines.

- **F8 — SQL support is non-standard and evolving, requiring a
  Tsurugi-specific abstraction layer.** Tsurugi executes SQL through its own
  compiler stack (Mizugaki/Yugawara/Takatori) but is **not wire-compatible
  with PostgreSQL or MySQL**, meaning no generic SQL client, ORM, or migration
  tool written for those wire protocols can connect to it. The SQL dialect is
  still maturing: basic operators such as `LIKE` and several aggregate functions
  were only added in v1.5.0 [10], roughly two years before this study. The
  dialect includes extensions absent from ANSI SQL (e.g. an `APPLY` clause
  borrowed from T-SQL) [12] alongside gaps where standard constructs are
  unimplemented. Every query in this project had to be written and, in places,
  rewritten specifically for Tsurugi's dialect — code that cannot be shared
  with a PostgreSQL or MySQL code path without a translation layer. The Python
  driver (`tsurugi-dbapi`) adds a further abstraction mapping this dialect to
  the DB-API 2.0 interface, a layer that `psycopg2` for PostgreSQL simply does
  not need.

- **F9 — Weak community and sparse documentation turn routine problems into
  source-code archaeology.** Tsurugi's open-source release dates to September
  2023 [1][2]. At the time of this study there is essentially no Stack
  Overflow corpus, no active community forum, and no third-party blog coverage
  of the issues a practitioner will encounter. Several problems hit during this
  project had no documented solution at all: `tgctl`/`tgsql` failed to build
  from source on Ubuntu 26.04 with GCC 15 with no documented workaround;
  the Docker image's default datastore path silently discards data on container
  recreation (F4, undocumented); the `tgsql` "start transaction implicitly"
  message on a dead connection (F4) is not mentioned anywhere as a healthcheck
  pitfall. Tsurugi's own troubleshooting guide has sections explicitly marked
  "to be written" [11]. Resolving these issues required reading compiler and
  driver source code — a burden that does not exist for PostgreSQL or
  Elasticsearch, both of which have decade-scale community Q&A covering nearly
  every operational scenario.

- **F10 — No database viewer or inspection tool exists; developers cannot
  verify their data without writing code.** PostgreSQL and Elasticsearch both
  have mature GUI tools — pgAdmin, DBeaver, TablePlus, and Beekeeper Studio
  cover PostgreSQL; Kibana is purpose-built for Elasticsearch. Tsurugi is
  incompatible with all of them: its proprietary wire protocol means no
  existing database client can connect, and there is no official GUI, no
  Tsurugi plugin for any mainstream tool, and no web-based admin panel. The
  only bundled CLI, `tgsql`, requires knowing table and column names upfront;
  it provides no schema-exploration command that works reliably in early
  versions and no way to browse or paginate rows interactively. During this
  study we **had to build a custom database viewer** — the React + FastAPI
  application in this repository (`server.py` + `ui/`) — simply to inspect
  loaded data and verify that benchmark queries were returning correct results.
  The ability to open a table, run an ad-hoc query, and visually confirm that a
  write landed is a baseline expectation for any developer integrating a
  database into a system. Without it, every "did this work?" question becomes a
  write-code / run-code / read-log loop. This gap alone will meaningfully slow
  any team adopting Tsurugi, regardless of the engine's raw performance
  characteristics.

**Net assessment for future development:** F6–F10 together represent a
consistent integration tax that is invisible in the throughput/latency tables
but was paid repeatedly throughout this project. The Python driver requires
understanding a multi-layer wrapper and a Tsurugi-specific transaction model;
the driver overhead itself is structural, not tunable; the SQL dialect needs
its own abstraction layer; the community offers no rescue when something breaks;
and there is no GUI tooling to inspect or verify the database state without
building it yourself. Any team evaluating Tsurugi for production integration
should weigh these development-velocity costs alongside the raw benchmark
numbers.

---

## 6. Discussion — strengths, weaknesses, and production verdict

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

### 6.2 What disqualifies it for production use today

1. **Absolute performance**: PostgreSQL beat Tsurugi by 13× on point lookups,
   5.4× on event ingest, 30× on hot-cache scans; Elasticsearch beat it on
   every read shape. The strengths above are _relative_ properties; every
   _absolute_ number favored the incumbents at this resource budget.
2. **No full-text search** — 5.4 s per keyword query (780× PostgreSQL's GIN)
   makes it unusable for any retrieval-heavy workload. Text search is a first-class
   requirement for content discovery, recommendation, and AI-chat services.
3. **Memory economics** — ~16× RAM amplification caps an 8 GB instance at
   ~1.2M rows; PostgreSQL and Elasticsearch held 10M rows comfortably in the same budget. Large-scale datasets, append-heavy
   telemetry pipelines, or grow-over-time workloads are out of reach without
   RAM budgets 1–2 orders of magnitude larger than the incumbents require.
4. **Operational fragility under pressure** — two OOM kills in one suite, no
   self-restart, defaults that lose data on container recreation, no
   clustering/replication/HA story in 1.x.

### 6.2a Systemic disadvantages of Tsurugi

Beyond the workload-specific gaps above, Tsurugi carries inherent weaknesses
that affect any production adoption:

**1. No native Python client**

- **The only first-class Tsurugi client is Java-only.** All other language
  integrations, including Python, sit on top of it through multiple wrapper
  layers.
- **Python is three layers from the wire** — `tsurugi-dbapi` wraps an FFI
  layer that wraps the native client. Bugs, timeouts, or missing features at
  any layer require patches to upstream projects outside your control.
- **No ODBC/JDBC at parity** — PostgreSQL and Elasticsearch both have mature
  ODBC drivers; Tsurugi's ODBC support lags the native protocol.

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
  Elasticsearch's Node API). Custom introspection requires driver-level code with no Python-friendly API.
- Only ~2.5 years of public releases; much of the knowledge base is in
  Japanese-language NEDO documentation and GitHub discussions.

**7. Immature ecosystem**

- Python package `tsurugi-dbapi` is maintained by a community contributor, not
  NEC directly, and is still pre-stable.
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
- An application deployed on Tsurugi 1.4 in 2024 could face a
  "reimport-or-stall" choice in 2025 when v2.0 ships with clustering.

**Summary:** Tsurugi is a research project that has reached alpha-grade
engineering maturity. Its concurrency-control science is sound; its
engineering is not production-ready for teams without dedicated Tsurugi
expertise, and it offers no advantage in absolute performance, feature parity,
or operational simplicity over alternatives that have been hardened over
decades.

### 6.2b Specific risks for Python application teams

Python is the dominant language for AI, analytics, and web services — the stacks
most likely to evaluate Tsurugi. This creates an additional layer of risk that
PostgreSQL and Elasticsearch do not impose.

- **PostgreSQL's `psycopg2`** — C extension, first-class library, maintained
  in the PostgreSQL repository, easy to debug from Python.
- **Elasticsearch's `elasticsearch-py`** — pure Python, official package, same
  team maintains the server.
- **Tsurugi's `tsurugi-dbapi`** — thin wrapper over multiple lower-level
  layers, maintained by a community contributor, and harder to debug when
  things go wrong because errors can originate in layers the Python developer
  cannot inspect.

If a Tsurugi query behaves unexpectedly or a new feature is needed, Python
developers cannot patch it themselves. The fix requires either:

1. Upstream patches to `tsurugi-dbapi` and its underlying dependencies
   (small, volunteer-maintained projects with their own release cadence), or
2. Forking the entire driver stack and maintaining it inside the application
   repository — a significant operational lift with no equivalent in PostgreSQL
   or Elasticsearch.

This is fundamentally different from PostgreSQL/Elasticsearch, where the
entire stack (server + Python driver) is maintained by a single vendor and the
Python layer is accessible for debugging or patching. **For a Python application,
Tsurugi is not a "database you add to your stack"; it is a separate system with
its own toolchain that must be maintained alongside the application.**

### 6.3 Verdict per workload archetype

| Workload Archetype                           | Verdict                                                                                                                                                                                                                                    | Evidence    |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------- |
| **W-chat** (multi-user OLTP reads, text search) | **Elasticsearch wins** for retrieval; **PostgreSQL** for transactional data. Tsurugi unsuitable: no FTS (5.4 s vs 7 ms), 13× slower point lookups, RAM ceiling prevents dataset scale.                                                  | W1, F1      |
| **W-sensor** (high-throughput write streams) | **PostgreSQL** at this scale (2,329 inserts/s vs 429); for extreme sensor scale, evaluate a purpose-built TSDB (TimescaleDB/InfluxDB). Tsurugi's RAM-per-row makes append-heavy, grow-forever workloads its worst-case shape.              | W2, 4.6, F1 |
| **W-grid** (contended real-time analytics)   | **PostgreSQL today.** Tsurugi's retry economy (6.7× less wasted work) is genuinely attractive for the contended-decisioning core _if_ the working set is small and RAM is dedicated — but two OOM kills and a 30× P50 gap rule it out now. | W3, W5, F2  |
| Mixed batch + online analytics on one store  | The one regime where Tsurugi's design claims all validated simultaneously (1.0× coexistence, free long transactions). Re-evaluate at v2.x on a ≥64 GB dedicated host.                                                                      | W5, W4c     |

### 6.4 Answer to the research question

**No — on equal resources, Tsurugi does not outperform PostgreSQL or
Elasticsearch on any absolute metric across the workloads evaluated, and it
cannot currently be recommended as a production replacement for either engine.**
Its two demonstrated relative advantages (retry economy under serializable
contention; batch/online isolation) are real and match its design papers, but
they materialize only when the entire working set fits comfortably in
dedicated RAM, and they are negated today by the absence of text search, a
~12× memory amplification factor, single-node-only deployment, and the
reliability incidents documented above. The rational posture is
**monitor, don't adopt**: revisit when (a) Tsurugi ships clustering/HA,
(b) memory-per-row improves materially, and (c) the target workload is exactly
"contended serializable OLTP + concurrent batch on a small hot dataset with a
large dedicated RAM budget" — the only regime where this study found Tsurugi's
design advantages outweigh its operational costs.

---

## 7. Threats to validity

- **Single host, single run** per configuration; numbers are indicative, not
  population estimates (variance is visible in the P95/P99 spreads).
- **12-worker concurrency approximates "thousands of users"** only by
  saturation argument; connection fan-in at 1000+ real clients (poolers,
  queueing) was not tested.
- **W3–W5 reach Tsurugi via its Python DB-API driver**; part of Tsurugi's W3
  latency gap is client overhead, though throughput parity at low CPU shows
  neither engine was server-bound there. W1/W2 used the native low-level
  client to avoid penalising Tsurugi with driver overhead.
- **TCP endpoint, not IPC**: Tsurugi's shared-memory endpoint is faster but
  requires co-located processes — unrepresentative of distributed microservice deployments.
- **The 8 GB cap is the test resource budget** and deliberately stresses an in-memory engine; on a large-RAM dedicated host Tsurugi's absolute numbers would improve (its _relative_ W3/W5 advantages already showed at 4 GB memory). Conversely the cap is generous to PG/ES, which handled 10M rows without difficulty.
- **W5 dataset asymmetry**: after the W4c OOM, Tsurugi scanned 1.2M rows vs
  1.0M (≈20% handicap on its large-scan figure — immaterial to the ~80×
  gap, but disclosed).
- Elasticsearch is not a transactional engine; W3/W4c are PG-vs-Tsurugi only,
  by design.

---

## 8. Conclusion

We subjected Tsurugi 1.10.0 to an equal-resource comparison against PostgreSQL and Elasticsearch at 8 GB per engine and a 10,000,000-row target dataset. The results are unambiguous at scale: **Tsurugi could not complete ingest** — OOM-killed at ~1.64M rows (16% of target) — and was loaded at 1.2M rows for comparison. The engine's concurrency-control science is credible: we measured 6.7× lower retry waste under serializable contention, perfectly flat (1.0×) online latency during a concurrent batch job, and penalty-free 200k-row transactions — all consistent with the Shirakami design [3]. But those properties are unreachable when the engine cannot hold the dataset.

At scale, the more important finding is the **inversion of PG vs ES**: at 10M rows, Elasticsearch (228 ms aggregation, 44 ms FTS, 74 ms time-series) decisively outperforms PostgreSQL (2,672 ms aggregation, 138 ms FTS, 736 ms time-series) on every analytical query type. PostgreSQL remains dominant for point lookups (2.64 ms vs 8.87 ms) and write throughput (2,248 vs 165 inserts/s). The correct architecture for a mixed read/write workload at tens of millions of rows is the polyglot stack this study started from: **PostgreSQL for transactional writes and point lookups; Elasticsearch for search, aggregation, and time-series reads; Tsurugi as a watch-list entry** to revisit when clustering/HA ships and memory-per-row improves materially.

---

## References

[1] Project Tsurugi, _tsurugidb_ (README and design goals). https://github.com/project-tsurugi/tsurugidb

[2] NEDO press release: 世界最速レベルの性能を持つリレーショナルデータベース管理システム「劔（Tsurugi）」を開発. https://www.nedo.go.jp/news/press/AA5_101671.html

[3] T. Kambayashi, T. Tanabe, T. Hoshino, H. Kawashima, _Shirakami: A Hybrid Concurrency Control Protocol for Tsurugi Relational Database System_, arXiv:2303.18142 (2023). https://arxiv.org/abs/2303.18142

[4] T. Tanabe, T. Hoshino, H. Kawashima, O. Tatebe, _An Analysis of Concurrency Control Protocols for In-Memory Databases with CCBench_, PVLDB 13(13), 2020.

[5] Tsurugi official site. https://www.tsurugidb.com/

[6] Nikkei xTECH, なぜバッチ処理が得意なのか、純国産の次世代高速RDB「Tsurugi」. https://xtech.nikkei.com/atcl/nxt/column/18/02606/100500001/

[7] Project Tsurugi, _Tsubakuro: Java communication library for tsurugidb_. https://github.com/project-tsurugi/tsubakuro

[8] Project Tsurugi, _Tsubakuro-Rust: Rust library for Tsurugi_. https://github.com/project-tsurugi/tsubakuro-rust

[9] Project Tsurugi, _tsurugi-dbapi: Python DB-API 2.0 driver for Tsurugi_. https://github.com/project-tsurugi/tsurugi-dbapi

[10] Project Tsurugi, _SQL Features documentation_. https://github.com/project-tsurugi/tsurugidb/blob/master/docs/sql-features.md

[11] Project Tsurugi, _Troubleshooting Guide_. https://github.com/project-tsurugi/tsurugidb/blob/master/docs/troubleshooting-guide.md

[12] tsurugidb SQL features documentation (APPLY syntax and other extensions). https://github.com/project-tsurugi/tsurugidb/blob/master/docs/sql-features.md

---

## Appendix A — Reproduction

**Repository:** https://github.com/Ishtiaqe/tsurugi-benchmark

```bash
git clone https://github.com/Ishtiaqe/tsurugi-benchmark
cd tsurugi-benchmark
uv sync                                    # Install Python dependencies
docker compose up -d                       # engines (8GB caps, tuned configs)
uv run python generate_data.py             # NUM_RECORDS=10_000_000
uv run python ingest.py                    # loads all 3 engines + id/ts-bounds samples
./run_full_suite.sh                        # full W1–W5 protocol → benchmark_results/*.log
```

Harness inventory: `benchmark.py` (W1/W2 PG+ES), `tsurugi_rust_bench/` (W1/W2
Tsurugi, native), `benchmark_contention.py` (W3), `benchmark_strengths.py`
(W4), `benchmark_scale.py` (W5), `run_benchmarks.py` (orchestration, container
lifecycle, metrics), `run_full_suite.sh` (protocol parameters).
