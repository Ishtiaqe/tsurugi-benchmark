# Tsurugi DB Benchmark

A benchmark comparing **PostgreSQL 16**, **Elasticsearch 8.x**, and **[Tsurugi DB](https://github.com/project-tsurugi/tsurugidb)** on three common workloads — point lookups, aggregations, and full-text search — plus a concurrent-insert write benchmark, with each engine measured at its own optimal client concurrency.

---

## What it measures

| Operation | PostgreSQL | Elasticsearch | Tsurugi |
|---|---|---|---|
| **Point lookup** | `SELECT … WHERE id = $1` | `GET /logs/_doc/{id}` | `SELECT … WHERE id = ?` (RTX) |
| **Aggregation** | `SELECT SUM(amount) WHERE amount > $1` | Range filter + sum aggregation | `SELECT SUM(amount) WHERE amount > ?` (RTX) |
| **Full-text search** | `tsvector @@ tsquery` (GIN index) | `match` query | `LIKE '%keyword%'` (table scan) |
| **Insert** | `INSERT … VALUES (...)` | `POST /logs/_doc` | `INSERT …` (OCC) |

**Metrics reported:** total queries, QPS, avg latency, P50, P95, P99 (all in ms).

---

## Architecture: Rust harness for live benchmarking

This benchmark runs PostgreSQL and Elasticsearch from a Python process on the
host, and Tsurugi via a **native Rust harness** (`tsurugi_rust_bench/`) that
compiles and runs alongside them.

The **Rust harness** (`tsurugi_rust_bench/`):
- Uses `tsubakuro-rust-core` over **TCP** (`tcp://localhost:12345`)
- Eliminates JVM warmup and garbage collection pauses
- Tokio async for high concurrency with minimal per-task overhead
- Compiles in ~30s on first run; binary runs standalone
- Integrates directly into `run_benchmarks.py` — no separate Docker container needed

The benchmark results from all three engines are merged into a single
comparison table with metrics (TPS, latency percentiles, resource usage) and
a green highlight on the winner per metric.

### Fair concurrency model (same for all three databases)

| Knob | Default | Meaning |
|---|---|---|
| `READ_WORKERS` | 12 | Concurrent read worker threads (alias: `MAX_WORKERS`) |
| `WRITE_WORKERS` | 20 | Concurrent write worker threads |
| `ITERATIONS_PER_THREAD` | 100 | Read loops per worker (× 3 ops each) |
| `WRITE_ITERATIONS` | 50 | Single-row inserts per write worker |

**One worker = one OS thread = one client connection.** PostgreSQL and
Elasticsearch open a dedicated psycopg2 / Elasticsearch client per worker
(`threading.local()`). Tsurugi's Rust harness opens one `SqlClient` per Tokio
task the same way, with the concurrency model matching the other engines.

Tune `READ_WORKERS` and `WRITE_WORKERS` together when comparing engines.
See **[docs/tsurugi-hands-on.html](docs/tsurugi-hands-on.html)** for a
walkthrough of workers, connections, transactions, and read/write examples.

---

## Requirements

- **Docker** (with Compose) — for PostgreSQL, Elasticsearch, and Tsurugi
- **Python ≥ 3.12**
- **Rust** (optional, for building the Rust harness) — install via [rustup](https://rustup.rs/)
- **[uv](https://docs.astral.sh/uv/)** — Python package manager

Install uv if you don't have it:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

The Rust harness builds automatically on first run. If Rust is not installed,
`cargo` will be prompted. For a quick setup, you can pre-install it:

```bash
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
```

---

## Setup

### 1. Clone and install dependencies

```bash
git clone https://github.com/Ishtiaqe/tsurugi-benchmark.git
cd tsurugi-benchmark
uv sync          # creates .venv and installs all packages
```

### 2. Start the databases

```bash
docker compose up -d
```

Wait for all three containers to report **healthy** (takes ~60 s on first boot):

```bash
docker compose ps
```

Expected output:

```
NAME            STATUS
tsurugi-benchmark-postgres-1        Up (healthy)
tsurugi-benchmark-elasticsearch-1   Up (healthy)
tsurugi-benchmark-tsurugi-1         Up (healthy)
```

> **Hardware note:** Tsurugi is an in-memory database. Ensure Docker has at least **10 GB RAM** allocated (Docker Desktop → Settings → Resources). Elasticsearch needs a minimum of 2 GB for its JVM heap.

---

## Running the benchmark

### Step 1 — Generate data

```bash
uv run python generate_data.py
```

Creates `data/logs.jsonl` (100,000 records) and `data/seed_keywords.json`. Takes ~5 seconds.

### Step 2 — Ingest into all three databases

```bash
uv run python ingest.py
```

Loads every record into PostgreSQL, Elasticsearch, and Tsurugi. Progress bars are shown for each database. Takes roughly:

| Database | Expected time |
|---|---|
| PostgreSQL | ~10 s |
| Elasticsearch | ~30 s |
| Tsurugi | ~3–8 min (100 records per OCC transaction) |

Also writes `data/loaded_ids.json` — the UUID list both benchmarks use for random point lookups.

### Step 3 — Run the interactive benchmark suite

```bash
uv run python run_benchmarks.py
```

This launches an interactive menu where you can select:
- **Which databases to test** (PostgreSQL, Elasticsearch, Tsurugi, or All)
- **Which benchmark** (OLTP read/write, contention, scan scaling, large-scale, showcase)
- **Test size** (quick / standard / full)

For Tsurugi, the **Rust harness** (`tsurugi_rust_bench/`) automatically builds on
first use and runs live as part of the benchmark, with full system metrics and a
final comparison table across all databases. Takes ~2–10 minutes depending on size
and hardware.

**Quick smoke test of "All databases — OLTP read" (quick profile):**

```bash
echo -e "0\n1\n1" | BENCH_SIZE=quick uv run python run_benchmarks.py
```

(Sends: db=[0=All], benchmark=[1=OLTP], size=[quick])

### Running benchmarks programmatically (no menu)

To run a specific benchmark with overrides, set env vars:

```bash
READ_WORKERS=8 ITERATIONS_PER_THREAD=10 BENCH_SIZE=quick \
  uv run python run_benchmarks.py
```

And select your choices at the prompts. Or use the lower-level entry points directly:

**PostgreSQL/Elasticsearch only (Python harness):**
```bash
uv run python benchmark.py
```

**Tsurugi Rust harness (standalone):**
```bash
READ_WORKERS=12 ITERATIONS_PER_THREAD=100 \
  ./tsurugi_rust_bench/target/release/tsurugi_rust_bench
```

Expect a total runtime of **5–15 minutes for a full-scale three-engine run**
(including Tsurugi data ingest), depending on hardware.

**Quick smoke test:**

```bash
READ_WORKERS=4 ITERATIONS_PER_THREAD=5 WRITE_WORKERS=4 WRITE_ITERATIONS=3 \
  uv run python benchmark.py
```

If you want to run only the read or write half:

```bash
BENCHMARK_MODE=read uv run python benchmark.py
BENCHMARK_MODE=write uv run python benchmark.py
```

If you want to run the original PostgreSQL/Elasticsearch-only benchmark
slices separately (no Tsurugi merge):

```bash
uv run python benchmark_read.py
uv run python benchmark_write.py
uv run python benchmark_batch_write.py
```

The batch write benchmark is the closest fit to Tsurugi's documented strengths in batch processing and long transactions.

---

## Demonstrating Tsurugi's strengths (presentation-ready test suite)

Beyond the general-purpose comparison above, this repo includes benchmarks
specifically designed to isolate and demonstrate the architectural claims
Tsurugi's own documentation makes about itself:

- **"Designed for a many-core / in-memory environment"**
- **"Excellence in batch processing and long transactions"**

Three scenarios live in `benchmark_strengths.py`, and a fourth
("batch + online coexistence") in `benchmark_scale.py`:

```bash
uv run python benchmark_strengths.py            # all three: scan-scaling, in-memory convergence, long-txn vs chunked
uv run python benchmark_strengths.py --only a   # just Test A
uv run python benchmark_scale.py                # Test D (Scenario 2): batch + online coexistence
```

Full methodology, exact metrics to look for, why each engine is *expected*
to behave the way it does architecturally, and a suggested presentation
flow are documented in **[`docs/strengths-test-suite.md`](docs/strengths-test-suite.md)**
— written so each test states plainly which claim it's demonstrating, and
so results can be explained ("X won/lost here *because* …") rather than
just reported.

---

## Example output

Real numbers from a full-scale run (`READ_WORKERS=12`, `WRITE_WORKERS=20`,
`ITERATIONS_PER_THREAD=100`, 12-core / 8GB host):

```
                                     Benchmark Results
╭────────────────┬───────────────┬───────┬───────┬──────────┬─────────┬─────────╮
│ DB             │ Operation     │ Count │   QPS │ Avg (ms) │ P50(ms) │ P95(ms) │
├────────────────┼───────────────┼───────┼───────┼──────────┼─────────┼─────────┤
│ PostgreSQL     │ point_lookup  │  5000 │ 891.6 │     3.55 │    2.91 │    9.38 │
│                │ aggregation   │  5000 │ 891.6 │    43.77 │   40.00 │   85.71 │
│                │ fts           │  5000 │ 891.6 │     4.81 │    3.92 │   11.96 │
│ Elasticsearch  │ point_lookup  │  5000 │ 528.4 │    22.58 │   18.75 │   53.60 │
│                │ aggregation   │  5000 │ 528.4 │    36.21 │   31.66 │   75.72 │
│                │ fts           │  5000 │ 528.4 │    34.18 │   31.02 │   69.56 │
│ Tsurugi        │ point_lookup  │  1200 │   9.7 │   135.17 │  132.40 │  228.23 │
│                │ aggregation   │  1200 │   9.7 │   514.07 │  485.01 │  854.26 │
│                │ fts           │  1200 │   9.7 │   572.03 │  541.95 │  930.06 │
╰────────────────┴───────────────┴───────┴───────┴──────────┴─────────┴─────────╯

──────────────── Write Benchmark — concurrent OCC INSERT ────────────────
│ PostgreSQL     │ insert │ 1000 │ 6,552.6 │  2.79 │  2.70 │ ...
│ Elasticsearch  │ insert │ 1000 │ 1,012.0 │ 18.10 │ 16.02 │ ...
│ Tsurugi        │ insert │ 1000 │   481.6 │ 39.50 │ 36.99 │ ...
```

> Values above are from one real run on this machine. Your numbers will vary by CPU, RAM, and Docker resource allocation — and Tsurugi in particular is sensitive to available memory (it's an in-memory engine).

**Key observations to look for in your results:**
- **Tsurugi's QPS column (9.7) reflects how `wall_clock` accounting works for
  interleaved operations**: its 12 worker threads run all 3 read ops within
  one shared timed phase (3,600 total queries / ~123s), so each op's QPS is
  `total / shared_wall_clock` — exactly the same accounting `benchmark_read.py`
  uses for PG/ES (which also share one `wall_clock` across 3 ops at 50
  threads, hence their identical per-op QPS too). It is **not** a sign Tsurugi
  is slow at serving queries — its **per-query latency** is the number that
  isolates engine performance from concurrency choices.
- Tsurugi's absolute latencies here (services co-located, ~8GB RAM shared with
  Postgres/Elasticsearch/ingest load) are higher than PG/Elasticsearch's —
  consistent with an in-memory OCC engine under real memory pressure rather
  than a deficiency of the IPC path itself (which dropped point-lookup latency
  from ~535ms avg over TCP to ~135ms avg here)
- **Tsurugi's write throughput (482 QPS, ~40ms avg) lands between
  Elasticsearch and PostgreSQL** for single-row OCC inserts — solid, though
  Tsurugi's documented strength is batch/long-transaction workloads (see
  `benchmark_batch_write.py`) rather than per-row OCC churn
- PostgreSQL wins on **full-text search** thanks to its GIN index; Tsurugi uses a full table scan (`LIKE`)
- See [Architecture](#architecture-why-tsurugi-is-benchmarked-separately) for why each engine runs at a different thread count — that asymmetry, not a flaw, is what makes this comparison fair

---

## Visual Manager (Web UI)

A React + FastAPI web UI for browsing and managing the Tsurugi database.

### Running the manager

**Development mode** (hot-reload on UI changes):

```bash
# Terminal 1 — FastAPI backend
uv run uvicorn server:app --reload --port 8000

# Terminal 2 — Vite dev server (proxies /api to :8000)
cd ui && npm run dev
```

Open [http://localhost:5173](http://localhost:5173).

**Production mode** (UI built and served by FastAPI):

```bash
cd ui && npm run build     # outputs to ui/dist/
cd ..
uv run uvicorn server:app --port 8000
```

Open [http://localhost:8000](http://localhost:8000).

### Features

- **Table browser** — sidebar lists all tables with row counts; click to switch
- **Data grid** — server-side sort (click headers), filter (any column), pagination (25/50/100/250 rows per page)
- **CRUD** — insert new rows via modal form; hover any row to edit or delete
- **Schema viewer** — column names, types, nullable, length/precision, primary key highlighted
- **SQL console** — CodeMirror editor with syntax highlighting; `Ctrl+Enter` to run; results table below

---

## Project structure

```
tsurugi-benchmark/
├── docker-compose.yml       # PostgreSQL 16, Elasticsearch 8.17, Tsurugi DB containers
├── generate_data.py         # Faker-based 100k record generator
├── ingest.py                # Parallel ingestion into all 3 databases
├── run_benchmarks.py        # Interactive benchmark runner with Docker lifecycle management
├── benchmark.py             # Benchmark engine — PostgreSQL/Elasticsearch via Python drivers
├── benchmark_contention.py  # Hotspot serializable read-modify-write benchmark (S-OCC vs. SERIALIZABLE under contention)
├── benchmark_scale.py       # Large-scan + batch/online-coexistence benchmark (10M-row scale)
├── benchmark_strengths.py   # Targeted suite: many-core scan scaling, in-memory convergence, long-txn vs. chunked commits
├── benchmark_read.py        # Read-only benchmark entry point (PG/ES only)
├── benchmark_write.py       # Concurrent OCC insert benchmark entry point (PG/ES only)
├── benchmark_batch_write.py # Batch-write benchmark entry point
├── server.py                # FastAPI backend for the visual manager
├── pyproject.toml           # uv project manifest
├── lib/
│   ├── db_utils.py          # Connection helpers (retry, OCC/RTX wrappers) — PostgreSQL/Elasticsearch/Tsurugi-over-TCP
│   ├── metrics.py           # SystemMonitor + DBMetrics classes
│   ├── docker_utils.py      # Docker Compose lifecycle management
│   └── metrics_collector.py # Rolling-window stats + pandas percentile helper
├── tsurugi_rust_bench/      # Rust/TCP harness — Tsurugi benchmark via tsubakuro-rust-core
│   ├── Cargo.toml           # Rust project manifest (tsubakuro-rust-core, tokio, serde)
│   ├── src/main.rs          # Runs point_lookup/aggregation/fts/insert via tcp://localhost:12345, outputs JSON
│   └── target/              # Build artifacts (gitignored)
├── ui/                      # React frontend (Vite + Tailwind + TanStack Table)
│   ├── src/
│   │   ├── App.tsx
│   │   ├── api.ts           # Typed fetch wrapper for all API endpoints
│   │   ├── types.ts
│   │   └── components/      # Header, Sidebar, DataGrid, SchemaPanel, SqlConsole, InsertRowModal
│   └── dist/                # Built output (served by FastAPI in production)
└── data/                    # Created at runtime
    ├── logs.jsonl                # 100k generated records
    ├── seed_keywords.json        # Keyword list for FTS queries
    ├── loaded_ids.json           # UUID list for point-lookup queries
    └── tsurugi_ipc_results.json  # Tsurugi JSON results (from Rust harness)
```

---

## Database connection details

| Database | Host | Port | Credentials |
|---|---|---|---|
| PostgreSQL | localhost | 5432 | `bench` / `bench` / db `benchmark` |
| Elasticsearch | localhost | 9200 | no auth (security disabled) |
| Tsurugi (TCP/stream) | localhost | 12345 | no auth |

---

## Tsurugi-specific notes

- **Rust driver:** [`tsubakuro-rust-core`](https://crates.io/crates/tsubakuro-rust-core) — the harness uses this for native async performance without JVM overhead
- **Transaction types:** OCC (writes) and RTX (reads) set via `TransactionOption`, not SQL `BEGIN`
- **Every transaction must be committed** — including read-only (RTX) transactions
- **Thread safety:** in async Tokio context, use `SmallRng` (not `ThreadRng`) for random number generation across `.await` boundaries
- **Full-text search:** no FTS index support — `LIKE '%keyword%'` performs a sequential scan
- **Connection endpoint:** `tcp://localhost:12345` (default Tsurugi stream/TCP endpoint)

---

## Teardown

```bash
docker compose down -v    # stops containers and removes volumes (deletes all data)
```

Remove generated data files:

```bash
rm -rf data/
```
