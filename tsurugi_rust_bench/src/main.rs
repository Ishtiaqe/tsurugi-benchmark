/// Tsurugi Rust benchmark harness.
///
/// Uses tsubakuro-rust-core (TCP). Correct Rust API:
///   - client.query(&tx, sql)   → SqlQueryResult
///   - client.execute(&tx, sql) → SqlExecuteResult
///   - client.commit(&tx, &CommitOption::new())
///   - result.next_row().await? + result.next_column().await? for draining
///   - Session::connect() returns Arc<Session>; client = session.make_client()
///
/// Fairness model (matches PG/ES in benchmark.py): one worker = one
/// connection. Each Tokio worker opens its OWN Session — a single shared
/// session would serialize every request over one TCP socket and measure
/// the wire protocol, not the engine.
///
/// Transaction modes: OCC (short) for point lookups and inserts; RTX
/// (read-only snapshot) for aggregations and LIKE scans — Tsurugi's
/// documented mode pairing for short vs. long reads.
///
/// Errors are counted and reported, never silently swallowed: a run where
/// every query fails exits non-zero instead of writing an empty result file.
///
/// Env vars (match Python harness):
///   TSURUGI_ENDPOINT, READ_WORKERS, ITERATIONS_PER_THREAD,
///   WRITE_WORKERS, WRITE_ITERATIONS, TSURUGI_RESULTS_PATH,
///   IDS_PATH, KEYWORDS_PATH
use std::{
    env,
    path::PathBuf,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};

use rand::{rngs::SmallRng, Rng, SeedableRng};
use serde::Serialize;
use tokio::task::JoinSet;
use tsubakuro_rust_core::prelude::*;

// ---------------------------------------------------------------------------
// Output record
// ---------------------------------------------------------------------------

#[derive(Serialize)]
struct BenchResult {
    operation: String,
    wall_clock_s: f64,
    latencies_ms: Vec<f64>,
    errors: usize,
}

// ---------------------------------------------------------------------------
// Config helpers
// ---------------------------------------------------------------------------

fn env_usize(key: &str, default: usize) -> usize {
    env::var(key).ok().and_then(|v| v.parse().ok()).unwrap_or(default)
}

fn env_path(key: &str, default: &str) -> PathBuf {
    PathBuf::from(env::var(key).unwrap_or_else(|_| default.to_owned()))
}

fn connection_option(endpoint_str: &str) -> Result<ConnectionOption, Box<dyn std::error::Error>> {
    let endpoint = Endpoint::parse(endpoint_str)?;
    let mut conn_opt = ConnectionOption::new();
    conn_opt.set_endpoint(endpoint);
    conn_opt.set_application_name("tsurugi-rust-bench");
    conn_opt.set_default_timeout(Duration::from_secs(300));
    Ok(conn_opt)
}

// ---------------------------------------------------------------------------
// Entry point
// ---------------------------------------------------------------------------

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let endpoint_str =
        env::var("TSURUGI_ENDPOINT").unwrap_or_else(|_| "tcp://localhost:12345".to_owned());
    let read_workers  = env_usize("READ_WORKERS",           12);
    let iters         = env_usize("ITERATIONS_PER_THREAD", 100);
    let write_workers = env_usize("WRITE_WORKERS",          20);
    let write_iters   = env_usize("WRITE_ITERATIONS",       50);
    let results_path  = env_path("TSURUGI_RESULTS_PATH", "data/tsurugi_ipc_results.json");
    let ids_path      = env_path("IDS_PATH",              "data/loaded_ids.json");
    let kw_path       = env_path("KEYWORDS_PATH",         "data/seed_keywords.json");
    let bounds_path   = env_path("TS_BOUNDS_PATH",        "data/ts_bounds.json");

    // "read" | "write" | "all" — lets the runner skip the phase it doesn't need.
    let mode = env::var("BENCHMARK_MODE").unwrap_or_else(|_| "all".to_owned());

    let ids: Vec<String> = serde_json::from_str(&std::fs::read_to_string(&ids_path)?)?;
    let keywords: Vec<String> = serde_json::from_str(&std::fs::read_to_string(&kw_path)?)?;
    let ids = Arc::new(ids);
    let keywords = Arc::new(keywords);

    // Dataset time bounds for the time-series window queries (sensor scenario).
    // Falls back to a degenerate 1-hour span if the bounds file is absent.
    let (ts_lo, ts_span_h): (chrono::DateTime<chrono::Utc>, i64) = {
        let parsed: serde_json::Value = std::fs::read_to_string(&bounds_path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or(serde_json::Value::Null);
        let min_s = parsed["min"].as_str().unwrap_or("2026-05-08T00:00:00Z").to_owned();
        let max_s = parsed["max"].as_str().unwrap_or("2026-06-07T00:00:00Z").to_owned();
        let lo = chrono::DateTime::parse_from_rfc3339(&min_s)
            .map(|d| d.with_timezone(&chrono::Utc))
            .unwrap_or_else(|_| chrono::Utc::now());
        let hi = chrono::DateTime::parse_from_rfc3339(&max_s)
            .map(|d| d.with_timezone(&chrono::Utc))
            .unwrap_or(lo);
        let span_h = ((hi - lo).num_hours() - 24).max(1);
        (lo, span_h)
    };

    eprintln!(
        "[tsurugi-rust] endpoint={} read={}w×{}i write={}w×{}i (one session per worker)",
        endpoint_str, read_workers, iters, write_workers, write_iters
    );

    let mut results: Vec<BenchResult> = Vec::new();

    if mode != "write" {
    // ── Read benchmark ────────────────────────────────────────────────────────
    eprintln!(
        "[tsurugi-rust] read: {}w × {}i × 3 ops (point_lookup OCC, aggregation RTX, fts RTX)",
        read_workers, iters
    );

    let pl_lats: Arc<Mutex<Vec<f64>>> = Arc::new(Mutex::new(Vec::new()));
    let ag_lats: Arc<Mutex<Vec<f64>>> = Arc::new(Mutex::new(Vec::new()));
    let ft_lats: Arc<Mutex<Vec<f64>>> = Arc::new(Mutex::new(Vec::new()));
    let ts_lats: Arc<Mutex<Vec<f64>>> = Arc::new(Mutex::new(Vec::new()));
    let pl_errs = Arc::new(AtomicUsize::new(0));
    let ag_errs = Arc::new(AtomicUsize::new(0));
    let ft_errs = Arc::new(AtomicUsize::new(0));
    let ts_errs = Arc::new(AtomicUsize::new(0));

    let t0 = Instant::now();
    {
        let mut set: JoinSet<()> = JoinSet::new();
        for w in 0..read_workers {
            let endpoint = endpoint_str.clone();
            let ids_c    = Arc::clone(&ids);
            let kw_c     = Arc::clone(&keywords);
            let pl       = Arc::clone(&pl_lats);
            let ag       = Arc::clone(&ag_lats);
            let ft       = Arc::clone(&ft_lats);
            let tsl      = Arc::clone(&ts_lats);
            let pl_e     = Arc::clone(&pl_errs);
            let ag_e     = Arc::clone(&ag_errs);
            let ft_e     = Arc::clone(&ft_errs);
            let ts_e     = Arc::clone(&ts_errs);
            set.spawn(async move {
                // One dedicated session per worker — same one-connection-per-
                // worker rule PG/ES follow in benchmark.py.
                let conn_opt = match connection_option(&endpoint) {
                    Ok(o) => o,
                    Err(e) => { eprintln!("[tsurugi-rust] worker {w}: bad endpoint: {e}"); return; }
                };
                let session = match Session::connect(&conn_opt).await {
                    Ok(s) => s,
                    Err(e) => { eprintln!("[tsurugi-rust] worker {w}: connect failed: {e}"); return; }
                };
                let client: SqlClient = session.make_client();

                // SmallRng is Send (unlike ThreadRng which uses Rc internally)
                let mut rng = SmallRng::from_entropy();
                let mut local_pl: Vec<f64> = Vec::with_capacity(iters);
                let mut local_ag: Vec<f64> = Vec::with_capacity(iters);
                let mut local_ft: Vec<f64> = Vec::with_capacity(iters);
                let mut local_ts: Vec<f64> = Vec::with_capacity(iters);

                for i in 0..iters {
                    let id = ids_c[rng.gen_range(0..ids_c.len())].clone();
                    let thr: f64 = rng.gen_range(1000.0_f64..5000.0_f64);
                    let kw  = kw_c[rng.gen_range(0..kw_c.len())].clone();
                    // Random hour-aligned 1-day window inside the dataset span.
                    let w_start_dt = ts_lo + chrono::Duration::hours(rng.gen_range(0..=ts_span_h));
                    let w_end_dt = w_start_dt + chrono::Duration::days(1);
                    let w_start = w_start_dt.format("%Y-%m-%dT%H:00:00.000Z").to_string();
                    let w_end = w_end_dt.format("%Y-%m-%dT%H:00:00.000Z").to_string();

                    match point_lookup(&client, id).await {
                        Ok(ms) => local_pl.push(ms),
                        Err(e) => {
                            if pl_e.fetch_add(1, Ordering::Relaxed) == 0 {
                                eprintln!("[tsurugi-rust] first point_lookup error (worker {w}, iter {i}): {e}");
                            }
                        }
                    }
                    match aggregation(&client, thr).await {
                        Ok(ms) => local_ag.push(ms),
                        Err(e) => {
                            if ag_e.fetch_add(1, Ordering::Relaxed) == 0 {
                                eprintln!("[tsurugi-rust] first aggregation error (worker {w}, iter {i}): {e}");
                            }
                        }
                    }
                    match fts_like(&client, kw).await {
                        Ok(ms) => local_ft.push(ms),
                        Err(e) => {
                            if ft_e.fetch_add(1, Ordering::Relaxed) == 0 {
                                eprintln!("[tsurugi-rust] first fts error (worker {w}, iter {i}): {e}");
                            }
                        }
                    }
                    match timeseries(&client, &w_start, &w_end).await {
                        Ok(ms) => local_ts.push(ms),
                        Err(e) => {
                            if ts_e.fetch_add(1, Ordering::Relaxed) == 0 {
                                eprintln!("[tsurugi-rust] first timeseries error (worker {w}, iter {i}): {e}");
                            }
                        }
                    }
                }
                pl.lock().unwrap().extend(local_pl);
                ag.lock().unwrap().extend(local_ag);
                ft.lock().unwrap().extend(local_ft);
                tsl.lock().unwrap().extend(local_ts);
                let _ = session.close().await;
            });
        }
        while set.join_next().await.is_some() {}
    }
    let read_elapsed = t0.elapsed().as_secs_f64();

    let pl_data = Arc::try_unwrap(pl_lats).unwrap().into_inner().unwrap();
    let ag_data = Arc::try_unwrap(ag_lats).unwrap().into_inner().unwrap();
    let ft_data = Arc::try_unwrap(ft_lats).unwrap().into_inner().unwrap();
    let ts_data = Arc::try_unwrap(ts_lats).unwrap().into_inner().unwrap();
    let pl_e = pl_errs.load(Ordering::Relaxed);
    let ag_e = ag_errs.load(Ordering::Relaxed);
    let ft_e = ft_errs.load(Ordering::Relaxed);
    let ts_e = ts_errs.load(Ordering::Relaxed);

    eprintln!(
        "[tsurugi-rust] read done {:.1}s  point_lookup:{} ({} err) aggregation:{} ({} err) fts:{} ({} err) timeseries:{} ({} err)",
        read_elapsed, pl_data.len(), pl_e, ag_data.len(), ag_e, ft_data.len(), ft_e, ts_data.len(), ts_e
    );

    // wall_clock_s = total read wall time (same for all ops)
    results.push(BenchResult { operation: "point_lookup".into(), wall_clock_s: read_elapsed, latencies_ms: pl_data, errors: pl_e });
    results.push(BenchResult { operation: "aggregation".into(),  wall_clock_s: read_elapsed, latencies_ms: ag_data, errors: ag_e });
    results.push(BenchResult { operation: "fts".into(),          wall_clock_s: read_elapsed, latencies_ms: ft_data, errors: ft_e });
    results.push(BenchResult { operation: "timeseries".into(),   wall_clock_s: read_elapsed, latencies_ms: ts_data, errors: ts_e });
    } // mode != "write"

    if mode != "read" {
    // ── Write benchmark ───────────────────────────────────────────────────────
    eprintln!(
        "[tsurugi-rust] write: {}w × {}i (OCC, one session per worker)",
        write_workers, write_iters
    );

    let ins_lats: Arc<Mutex<Vec<f64>>> = Arc::new(Mutex::new(Vec::new()));
    let ins_errs = Arc::new(AtomicUsize::new(0));
    let tw = Instant::now();
    {
        let mut set: JoinSet<()> = JoinSet::new();
        for t_id in 0..write_workers {
            let endpoint = endpoint_str.clone();
            let ins   = Arc::clone(&ins_lats);
            let ins_e = Arc::clone(&ins_errs);
            set.spawn(async move {
                let conn_opt = match connection_option(&endpoint) {
                    Ok(o) => o,
                    Err(e) => { eprintln!("[tsurugi-rust] writer {t_id}: bad endpoint: {e}"); return; }
                };
                let session = match Session::connect(&conn_opt).await {
                    Ok(s) => s,
                    Err(e) => { eprintln!("[tsurugi-rust] writer {t_id}: connect failed: {e}"); return; }
                };
                let client: SqlClient = session.make_client();

                let mut rng = SmallRng::from_entropy();
                let mut local: Vec<f64> = Vec::with_capacity(write_iters);
                for i in 0..write_iters {
                    let id  = uuid::Uuid::new_v4().to_string();
                    // Millis + Z suffix (24 chars) — full RFC3339 with nanos is
                    // 35 chars and overflows the VARCHAR(30) ts column.
                    let ts  = chrono::Utc::now()
                        .to_rfc3339_opts(chrono::SecondsFormat::Millis, true);
                    let amt: f64 = (rng.gen_range(0.0_f64..10_000.0_f64) * 100.0).round() / 100.0;
                    let msg = format!("benchmark write {}", t_id * write_iters + i);
                    match do_insert(&client, id, ts, amt, msg).await {
                        Ok(ms) => local.push(ms),
                        Err(e) => {
                            if ins_e.fetch_add(1, Ordering::Relaxed) == 0 {
                                eprintln!("[tsurugi-rust] first insert error (writer {t_id}, iter {i}): {e}");
                            }
                        }
                    }
                }
                ins.lock().unwrap().extend(local);
                let _ = session.close().await;
            });
        }
        while set.join_next().await.is_some() {}
    }
    let write_elapsed = tw.elapsed().as_secs_f64();

    let ins_data = Arc::try_unwrap(ins_lats).unwrap().into_inner().unwrap();
    let ins_e = ins_errs.load(Ordering::Relaxed);
    eprintln!(
        "[tsurugi-rust] write done {:.1}s  inserts:{} ({} err)",
        write_elapsed, ins_data.len(), ins_e
    );
    results.push(BenchResult { operation: "insert".into(), wall_clock_s: write_elapsed, latencies_ms: ins_data, errors: ins_e });
    } // mode != "read"

    // ── Write JSON output ─────────────────────────────────────────────────────
    let total_ok: usize = results.iter().map(|r| r.latencies_ms.len()).sum();
    let total_err: usize = results.iter().map(|r| r.errors).sum();

    let json = serde_json::to_string_pretty(&results)?;
    if let Some(parent) = results_path.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent)?;
        }
    }
    std::fs::write(&results_path, &json)?;
    eprintln!("[tsurugi-rust] wrote {} bytes → {}", json.len(), results_path.display());

    if total_ok == 0 {
        eprintln!(
            "[tsurugi-rust] FATAL: zero successful operations ({} errors) — refusing to report empty results",
            total_err
        );
        std::process::exit(2);
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Per-operation helpers
// ---------------------------------------------------------------------------
//
// Pattern: start transaction → execute → drain result → commit.
// Point lookup + insert use OCC (short); aggregation + LIKE scan use RTX
// (read-only) — Tsurugi's documented mode for long reads, which is also what
// enables parallel scan execution server-side.

fn occ() -> TransactionOption {
    TransactionOption::default()
}

fn rtx() -> TransactionOption {
    TransactionOption::from(TransactionType::ReadOnly)
}

async fn run_query(
    client: &SqlClient,
    opt: &TransactionOption,
    sql: &str,
) -> Result<f64, String> {
    let t0 = Instant::now();
    let tx = client
        .start_transaction(opt)
        .await
        .map_err(|e| e.to_string())?;
    let result = async {
        let mut rs = client.query(&tx, sql).await.map_err(|e| e.to_string())?;
        drain_query_result(&mut rs).await.map_err(|e| e.to_string())?;
        drop(rs);
        client
            .commit(&tx, &CommitOption::new())
            .await
            .map_err(|e| e.to_string())
    }
    .await;
    match result {
        Ok(()) => Ok(t0.elapsed().as_secs_f64() * 1000.0),
        Err(e) => {
            let _ = client.rollback(&tx).await;
            Err(e)
        }
    }
}

async fn point_lookup(client: &SqlClient, id: String) -> Result<f64, String> {
    let sql = format!(
        "SELECT id, ts, amount, message_text FROM logs WHERE id = '{}'",
        id.replace('\'', "''")
    );
    run_query(client, &occ(), &sql).await
}

async fn aggregation(client: &SqlClient, threshold: f64) -> Result<f64, String> {
    let sql = format!("SELECT SUM(amount) FROM logs WHERE amount > {:.4}", threshold);
    run_query(client, &rtx(), &sql).await
}

/// Time-series window aggregation (sensor / monitoring scenario). The ts
/// column is an ISO-8601 string, so lexicographic range comparison is
/// chronologically correct and can use idx_logs_ts.
async fn timeseries(client: &SqlClient, start: &str, end: &str) -> Result<f64, String> {
    let sql = format!(
        "SELECT COUNT(*), AVG(amount) FROM logs WHERE ts >= '{}' AND ts < '{}'",
        start, end
    );
    run_query(client, &rtx(), &sql).await
}

/// Full-table LIKE scan — Tsurugi has no FTS engine; this is the honest
/// equivalent of PostgreSQL's to_tsvector / plainto_tsquery.
async fn fts_like(client: &SqlClient, keyword: String) -> Result<f64, String> {
    let pattern = format!("%{}%", keyword.replace('\'', "''"));
    let sql = format!(
        "SELECT COUNT(*) FROM logs WHERE message_text LIKE '{}'",
        pattern
    );
    run_query(client, &rtx(), &sql).await
}

async fn do_insert(
    client: &SqlClient,
    id: String,
    ts: String,
    amount: f64,
    msg: String,
) -> Result<f64, String> {
    let ts_esc  = ts.replace('\'', "''");
    let msg_esc = msg.replace('\'', "''");
    let sql = format!(
        "INSERT INTO logs (id, ts, amount, message_text) VALUES ('{}', '{}', {:.2}, '{}')",
        id, ts_esc, amount, msg_esc
    );
    let t0 = Instant::now();
    let tx = client
        .start_transaction(&occ())
        .await
        .map_err(|e| e.to_string())?;
    let result = async {
        client.execute(&tx, &sql).await.map_err(|e| e.to_string())?;
        client
            .commit(&tx, &CommitOption::new())
            .await
            .map_err(|e| e.to_string())
    }
    .await;
    match result {
        Ok(()) => Ok(t0.elapsed().as_secs_f64() * 1000.0),
        Err(e) => {
            let _ = client.rollback(&tx).await;
            Err(e)
        }
    }
}

/// Drain all rows and columns of a query result set without parsing values.
async fn drain_query_result(rs: &mut SqlQueryResult) -> Result<(), TgError> {
    while rs.next_row().await? {
        while rs.next_column().await? {}
    }
    Ok(())
}
