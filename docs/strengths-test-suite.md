# Tsurugi Strengths Test Suite

A presentation-ready set of benchmarks that isolate the two architectural
claims Tsurugi's own documentation makes about itself:

> 1. "Designed for a many-core / in-memory environment"
> 2. "Excellence in batch processing and long transactions"

The general-purpose benchmarks elsewhere in this repo (`benchmark.py`,
`benchmark_contention.py`, `benchmark_scale.py`) compare engines on
*workload shape* (point lookups, contention, scan throughput). This suite
instead targets *specific architectural properties* — each test is designed
so that **the property under test is the dominant factor in the result**,
and a confident claim can be made about *why* an engine won or lost, not
just *that* it did.

All tests run against the live `logs` table (10,000,000 rows) loaded by
`ingest.py`. Run `uv run python ingest.py` first if you haven't already —
see the main [README](../README.md) for the full setup.

---

## Quick reference — which test demonstrates what

| # | Test | Tsurugi claim under test | Run it with |
|---|------|--------------------------|-------------|
| A | Parallel Scan Scaling | Many-core: more simultaneous queries → more aggregate throughput | `uv run python benchmark_strengths.py --only a` |
| B | In-Memory Working-Set Convergence | In-memory: repeat queries converge to a low, stable "hot" latency | `uv run python benchmark_strengths.py --only b` |
| C | Long Transaction vs. Chunked Commits | Long transactions: no penalty for holding a transaction open across heavy work | `uv run python benchmark_strengths.py --only c` |
| D | Batch + Online Coexistence | Batch processing: a big background job doesn't starve foreground OLTP latency | `uv run python benchmark_scale.py` (Scenario 2) |

Run the whole A/B/C suite in one go with:

```bash
uv run python benchmark_strengths.py
```

Each test is independently runnable (`--only a/b/c`) so you can re-run just
the one you're presenting without waiting through the others — useful when
demoing live and a question sends you back to a specific result.

---

## Test A — Parallel Scan Scaling

**Claim under test:** *"Designed for a many-core environment"* — does
running more queries at once actually get more total work done, or does it
just create a longer queue for one shared bottleneck?

### What it does

The same heavy aggregation —

```sql
SELECT COUNT(*), AVG(amount), MIN(amount), MAX(amount)
FROM logs WHERE amount > 100
```

(`amount` is uniform-random over `[0, 10000]`, so `> 100` matches ~99% of
rows — this forces a near-full-table scan + aggregation regardless of any
index, making it expensive enough to be CPU/scan-bound rather than
network/protocol-bound) — is issued at increasing levels of concurrency:
**1, 4, 8, and 12 simultaneous queries** (configurable via
`STRENGTHS_SCAN_CONCURRENCIES`), each level run by its own pool of worker
threads with **independent connections** (so the test measures engine-side
parallelism, not connection multiplexing).

At each level we record every individual query's latency *and* the
wall-clock time for the whole batch, then compute:

```
aggregate throughput (q/s) = (concurrency × queries-per-worker) / wall-clock seconds
```

### How to read the results

The table's last column, **"q/s vs. C=1"**, is the headline number — it's
each concurrency level's aggregate throughput relative to the single-query
baseline:

- **Above 1.0x and climbing** as concurrency rises toward the host's core
  count (12 in this environment) → the engine is genuinely exploiting
  multiple cores: more simultaneous work yields more total completed work
  per second. This is what "designed for many-core" should look like in
  practice.
- **Flat around 1.0x, or declining** → concurrent queries are purely
  competing for one shared resource (a single executor thread, a global
  lock, buffer-pool/heap contention). Per-query latency rises roughly in
  proportion to the crowd, and the system effectively serializes work that
  looks parallel from the outside.

### Why each engine is expected to behave the way it does

- **PostgreSQL** uses a **process-per-connection** model: each connection
  is its own OS process with its own memory, competing for the shared
  buffer pool and for CPU via the OS scheduler. Running N heavy scans
  concurrently means N processes time-slicing the same cores and fighting
  over the same cached pages — aggregate throughput tends to plateau early
  (often well below the core count) as I/O and cache-eviction overhead
  start to dominate.
- **Elasticsearch** parallelizes within a query via its thread pools (the
  `search` pool has a bounded size, commonly tied to core count), but a
  single JVM heap and shared segment-merge/GC activity become the
  contention point under concurrent heavy aggregations — expect throughput
  to climb initially and then flatten as the JVM-level bottleneck is hit.
- **Tsurugi** is explicitly built around a **task-based scheduler that
  spreads SQL execution across a configurable thread pool**
  (`sql.thread_pool_size`, `sql.default_partitions`,
  `sql.stealing_enabled` — see `docs/tsurugi-benchmark-notes.md`), with
  scans themselves parallelizable (`sql.scan_default_parallel`). The
  architectural bet is that aggregate throughput should keep climbing
  through the core count rather than flattening early. **This test is
  exactly the shape that bet should pay off in — or be exposed as not
  paying off, if it doesn't.**

> *Fill in after running:* which engine showed the steepest aggregate-q/s
> climb from C=1 to C=12? Did any engine's per-query latency stay nearly
> flat as concurrency rose (the signature of true parallel headroom), or
> did all three show roughly linear latency growth (the signature of
> serialization somewhere in the stack)?

---

## Test B — In-Memory Working-Set Convergence

**Claim under test:** *"Designed for an in-memory environment"* — once data
has been touched, does the engine serve repeat access to it from memory at
a low, stable latency, or does each access still pay a meaningful
disk/cache-lookup tax?

### What it does

The *same* heavy aggregation from Test A is run **`WARMUP_ROUNDS` times in a
row, single-threaded**, on a single connection. Round 1 is "cold" — none of
the relevant pages/segments/structures are resident. Later rounds should
benefit from whatever in-memory residency the engine establishes after the
first touch.

Running this single-threaded and back-to-back deliberately removes the
concurrency variable from Test A — this isolates the *caching/memory*
story on its own.

### How to read the results

- **Cold → hot speedup**: round-1 latency divided by the fastest later
  round. A large, *stable* speedup (the "hot" rounds stay fast, they don't
  creep back up) shows the engine is successfully keeping the working set
  resident and serving repeats from memory — this is the in-memory story
  working as advertised.
- **The hot-state floor itself matters as much as the speedup ratio.** An
  engine whose execution path is fundamentally in-memory-oriented should
  converge to a *lower absolute floor* than one that's disk-page-oriented
  with a cache layered on top — because even a 100%-cache-hit disk-page
  read still pays page-format/translation overhead that a native in-memory
  structure doesn't.
- The full per-round sequence is printed so you can show the *shape* of
  convergence live — a steep one-time drop vs. a gradual ramp tells you
  something about how the engine builds up its resident working set.

### Why each engine is expected to behave the way it does

- **PostgreSQL** caches disk pages in `shared_buffers` and relies on the OS
  page cache as a second tier. Once 99% of a 10M-row table's relevant pages
  are resident, repeat scans should speed up substantially — but each row
  is still read through the heap's on-disk page format, so there's a floor
  below which it won't go no matter how "hot" the cache is.
- **Elasticsearch** caches at the OS filesystem level (segment files) and
  within the JVM (query/request caches, field data). Convergence depends on
  whether the aggregation can hit a cacheable path — `MIN`/`MAX`/`AVG`
  recomputation over a `range` filter is not trivially cacheable the way an
  exact-match filter is, so don't be surprised if Elasticsearch shows a
  smaller cold→hot gap than the others here.
- **Tsurugi**'s documentation frames it as built around in-memory data
  structures from the ground up, not a disk engine with a cache bolted on.
  **If that framing holds, Tsurugi should show both a meaningful cold→hot
  speedup *and* the lowest hot-state floor of the three** — the "repeat
  work costs almost nothing once resident" story.

> *Fill in after running:* which engine had the lowest absolute "hot"
> latency (the floor)? Which had the largest cold→hot ratio? Did any
> engine's "hot" rounds stay flat, or drift back upward (signaling the
> working set didn't actually stay resident)?

---

## Test C — Long Transaction vs. Chunked Commits

**Claim under test:** *"Excellence in ... long transactions"* — does
holding a transaction open across a large amount of work cost the engine
something structural (locks, MVCC bloat, log pressure), or does it handle
it as gracefully as many small transactions?

### What it does

For each engine, `LONGTXN_ROWS` (default 300,000) **brand-new** rows are
inserted two ways, run sequentially so the two approaches never compete for
resources:

- **(a) "long"** — all rows inserted and held **uncommitted in a single
  transaction**, committed only at the very end.
- **(b) "chunked"** — the same rows inserted via many short transactions,
  **committing every `LONGTXN_CHUNK_SIZE` rows** (default 2,000).

Every inserted row is tagged with a unique, run-specific prefix in
`message_text`; immediately after each measurement, those rows are deleted
(`cleanup_inserted`) so the table returns to its original 10,000,000-row
state and the test is safely repeatable (including live, in front of an
audience, more than once).

### How to read the results

The headline number is **"Long vs. chunked"**: the long-transaction
approach's rows/sec divided by the chunked approach's rows/sec, *for the
same engine*.

- **Close to or above 1.0x** → the engine genuinely handles long
  transactions well: it doesn't need artificial chunking to perform, because
  it isn't paying a cost that scales with transaction duration or size. This
  is the "excellence in long transactions" claim holding up — and it usually
  *also* means the long approach wins outright, since it avoids the repeated
  per-commit overhead the chunked approach pays N/chunk_size times.
- **Well below 1.0x** → the engine pays a real, measurable tax for keeping
  a transaction open across a lot of work (lock accumulation, MVCC/vacuum
  pressure from long-lived snapshots, undo/redo log buildup, replica-lag
  risk in a replicated deployment). The bigger the gap, the more the engine
  is implicitly telling you "break your batch jobs into small commits, or
  pay for it."
- **An outright error/timeout on the "long" row** is the most dramatic
  version of the same story — the engine couldn't complete the long
  transaction at all within reasonable limits.

### Why each engine is expected to behave the way it does

- **PostgreSQL**'s MVCC means a long-running transaction holds back the
  vacuum horizon — every row version created anywhere in the database while
  the transaction is open must be retained until it commits. At 300K rows
  inserted in one transaction this is unlikely to be *catastrophic*, but
  expect to see *some* relative slowdown vs. chunked commits, growing with
  row count — and in a busier production database, this exact mechanism is
  the classic "why is my table bloating" root cause traced back to one
  long-lived transaction.
- **Elasticsearch** doesn't really have multi-document ACID transactions in
  the traditional sense — `insert_rows` for it always goes through the bulk
  API in chunks (there is no meaningful "hold 300K docs uncommitted" mode to
  test). It's included for completeness/contrast, but this test is
  fundamentally not about Elasticsearch's design space — say so plainly if
  presenting this; don't force a comparison the architecture doesn't support.
- **Tsurugi**'s OCC model validates at *commit* time based on the actual
  read/write sets involved — its cost model is **not** "proportional to how
  long the transaction has been open" the way lock-accumulation or
  MVCC-retention costs are. The architectural bet here is that Tsurugi
  should show **little to no penalty** for the long-transaction approach —
  potentially even winning outright by skipping ~150 redundant commit
  round-trips that the chunked approach pays for. **This is arguably the
  single cleanest test in the suite for the "long transactions" claim**,
  because it isolates transaction *duration/size* as the only variable.

> *Fill in after running:* did Tsurugi's long-transaction throughput beat
> its own chunked throughput (the strongest possible version of the claim)?
> How much relative penalty (if any) did PostgreSQL show for the long
> approach? Did either non-Elasticsearch engine show signs of strain
> (memory growth, slowdown over the run, errors) specifically in the long
> mode?

---

## Test D — Batch + Online Coexistence

*(Implemented in `benchmark_scale.py`, Scenario 2 — included here because
it's the most direct real-world demonstration of the "batch processing"
half of the claim, and pairs naturally with Test C in a presentation.)*

**Claim under test:** *"Batch processing and analytics jobs running
concurrently with high-throughput online transaction processing on the same
database, without compromise"* — Tsurugi's own words for its design goal.

### What it does

For each engine: measure point-lookup latency from a pool of "online"
worker threads for 30 seconds with **no other load** (the baseline), then
measure it again **while a separate worker bulk-inserts 200,000 rows in one
large batch job**. The question is not "how fast is the batch job" — it's
**"does online traffic notice the batch job is running?"**

```bash
uv run python benchmark_scale.py
```

(Scenario 1 in that script — large-scan throughput at 10M-row scale — is
also relevant background for this suite; see its own in-script
documentation. Scenario 2 is the coexistence test described here.)

### How to read the results

The headline number is **"Slowdown vs. baseline"**: mean point-lookup
latency *while the batch runs*, divided by mean latency *with no batch
running at all* — for the same engine.

- **Close to 1.0x** → true coexistence. The engine is running both
  workloads side by side without either starving the other — exactly the
  "without compromise" claim.
- **A large multiple (2x, 5x, 10x...)** → the batch job is consuming
  resources (locks, I/O bandwidth, CPU, buffer-pool churn) that online
  queries depend on, and online latency degrades visibly while it runs.
  In production this is the "why did checkout get slow at 2am when the
  nightly ETL kicked off" problem.

### Why each engine is expected to behave the way it does

- **PostgreSQL**: a 200K-row bulk insert generates substantial WAL traffic
  and competes for buffer-pool slots and checkpoint I/O bandwidth — all
  shared with online point-lookups hitting the same table. Expect a visible
  (if not huge, at this batch size) slowdown.
- **Elasticsearch**: bulk indexing triggers segment creation/merging and
  refresh cycles, all of which compete with `GET` requests for the same
  JVM heap, I/O, and (during merges) CPU. Expect the most pronounced
  slowdown of the three here, as Elasticsearch's write path is the heaviest
  relative to its read path.
- **Tsurugi**: this scenario is *the* direct test of Tsurugi's headline
  coexistence claim — its OCC model means the batch job's writes don't
  acquire long-held locks that block online readers (RTX reads don't
  conflict with OCC writes the way 2PL readers/writers do), and its
  scheduler is designed to interleave both workloads' tasks across the
  thread pool rather than let one starve the other.

> *Fill in after running:* which engine had the smallest slowdown
> multiplier? Did any engine's online P99 latency spike dramatically (even
> if its average held up) — a sign of intermittent starvation rather than
> steady degradation?

---

## Running the suite live — suggested presentation flow

1. **Open with Test D (coexistence)** — it's the most viscerally relatable
   ("will my dashboard get slow during the nightly batch job?") and sets up
   *why* the next three tests matter architecturally.
2. **Test C (long txn vs. chunked)** — explains *one concrete mechanism*
   behind Test D's result: if an engine can run a long transaction without
   penalty, it doesn't need to chop batch work into tiny pieces that
   constantly compete with online traffic for commit slots.
3. **Test A (parallel scan scaling)** — pivots to the "many-core" half of
   the claim; shows whether throwing more concurrent work at the engine
   produces more completed work or just a longer queue.
4. **Test B (in-memory convergence)** — the most "under the hood" test;
   good as a closer for an audience that wants to understand *why* the
   numbers in A/C/D look the way they do (a fast engine that can't keep its
   working set resident will eventually look slow at real-world scale no
   matter how good its concurrency story is, and vice versa).

Each test is runnable standalone (`--only a/b/c` for the strengths suite,
`benchmark_scale.py` for D), takes well under a few minutes, and — for Test
C specifically — **cleans up after itself**, so re-running any test on
demand mid-presentation (e.g. to answer "can you show that again?") is
safe.

## Tuning the suite for your audience / time budget

All scenarios are env-var configurable (see the top of `benchmark_strengths.py`
and `benchmark_scale.py` for the full list):

```bash
# Faster, lighter run (good for a quick live demo / dry run):
STRENGTHS_SCAN_CONCURRENCIES=1,4,8 STRENGTHS_SCAN_REPEATS=2 \
STRENGTHS_WARMUP_ROUNDS=5 \
STRENGTHS_LONGTXN_ROWS=100000 STRENGTHS_LONGTXN_CHUNK_SIZE=2000 \
  uv run python benchmark_strengths.py

# Heavier run that pushes concurrency to the host's full core count (12):
STRENGTHS_SCAN_CONCURRENCIES=1,2,4,6,8,12 STRENGTHS_SCAN_REPEATS=5 \
  uv run python benchmark_strengths.py --only a
```

Run a dry run at lower intensity *before* presenting — note the wall-clock
time each scenario takes on your hardware, and budget the live demo
accordingly (Test A and D are the longest-running; Test B and C are
comparatively quick).
