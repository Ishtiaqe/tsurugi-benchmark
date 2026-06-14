"""Run a batch-write benchmark that favors long transactions and bulk ingest."""
import os
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed

import psycopg2.extras
import tsurugi_dbapi as tsurugi
from elasticsearch import helpers as es_helpers

from benchmark import (
    Result,
    TsurugiRunner,
    ElasticsearchRunner,
    PostgresRunner,
    _make_record,
    console,
    print_results,
)

BATCH_WORKERS = int(os.getenv("BATCH_WORKERS", "10"))
BATCH_ROWS_PER_WORKER = int(os.getenv("BATCH_ROWS_PER_WORKER", "1000"))


def _insert_batch_postgres(runner: PostgresRunner, records: list[dict]) -> float:
    conn = runner.get_conn()
    rows = [(r["id"], r["timestamp"], r["amount"], r["message_text"]) for r in records]
    t0 = time.monotonic()
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO logs (id, ts, amount, message_text) VALUES %s",
            rows,
            page_size=len(rows),
        )
    return (time.monotonic() - t0) * 1000


def _insert_batch_elasticsearch(runner: ElasticsearchRunner, records: list[dict]) -> float:
    es = runner.get_conn()
    t0 = time.monotonic()

    def _doc_gen():
        for record in records:
            yield {
                "_index": "logs",
                "_id": record["id"],
                "_source": {
                    "id": record["id"],
                    "timestamp": record["timestamp"],
                    "amount": record["amount"],
                    "message_text": record["message_text"],
                },
            }

    for ok, info in es_helpers.streaming_bulk(es, _doc_gen(), chunk_size=len(records), raise_on_error=False):
        if not ok:
            raise RuntimeError(f"Elasticsearch bulk insert failed: {info}")
    return (time.monotonic() - t0) * 1000


def _insert_batch_tsurugi(runner: TsurugiRunner, records: list[dict]) -> float:
    conn = runner.get_conn()
    t0 = time.monotonic()
    try:
        conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
        cur = conn.cursor()
        for record in records:
            cur.execute(
                "INSERT INTO logs (id, ts, amount, message_text) VALUES (?, ?, ?, ?)",
                (
                    record["id"],
                    record["timestamp"],
                    float(record["amount"]),
                    record["message_text"][:999],
                ),
            )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return (time.monotonic() - t0) * 1000


def _run_worker(runner, results: deque, errors: list) -> None:
    records = [_make_record() for _ in range(BATCH_ROWS_PER_WORKER)]
    try:
        if isinstance(runner, PostgresRunner):
            latency_ms = _insert_batch_postgres(runner, records)
        elif isinstance(runner, ElasticsearchRunner):
            latency_ms = _insert_batch_elasticsearch(runner, records)
        else:
            latency_ms = _insert_batch_tsurugi(runner, records)
        results.append(Result(runner.db_name, "insert", latency_ms))
    except Exception as exc:
        errors.append((runner.db_name, "insert", str(exc)))


def main() -> None:
    console.print(
        f"\n[bold]Batch Write Benchmark[/bold] — "
        f"{BATCH_WORKERS} workers × {BATCH_ROWS_PER_WORKER} rows per worker"
    )
    console.print(
        "This benchmark batches all inserts in one transaction per worker to favor long transactions and bulk ingest.\n"
    )

    write_runners = [PostgresRunner(), ElasticsearchRunner(), TsurugiRunner()]
    write_results: deque = deque()
    write_errors: list = []
    write_wall_clock: dict[tuple, float] = {}

    for runner in write_runners:
        db_name = runner.db_name
        console.print(f"[bold]{db_name}[/bold]")
        results_for_db = deque()
        errors_for_db = []

        with ThreadPoolExecutor(max_workers=BATCH_WORKERS) as pool:
            console.print(f"  Pre-warming {BATCH_WORKERS} connections…", end=" ")
            warm_futs = [pool.submit(runner.get_conn) for _ in range(BATCH_WORKERS)]
            for fut in as_completed(warm_futs):
                if exc := fut.exception():
                    console.print(f"\n  [yellow]Pre-warm error: {exc}[/yellow]")
            console.print("done.")

            t_start = time.monotonic()
            futures = [pool.submit(_run_worker, runner, results_for_db, errors_for_db) for _ in range(BATCH_WORKERS)]
            for fut in as_completed(futures):
                if exc := fut.exception():
                    console.print(f"  [red]Worker exception:[/red] {exc}")

        elapsed = time.monotonic() - t_start
        write_wall_clock[(db_name, "insert")] = elapsed
        write_results.extend(results_for_db)
        write_errors.extend(errors_for_db)

        count = len(results_for_db)
        qps = count * BATCH_ROWS_PER_WORKER / elapsed if elapsed > 0 else 0
        console.print(
            f"  Finished in [cyan]{elapsed:.1f}s[/cyan] — "
            f"[green]{count:,}[/green] batches, [bold]{qps:,.0f} rows/s[/bold]"
        )
        if errors_for_db:
            console.print(f"  [yellow]Errors:[/yellow] {len(errors_for_db)}")
            for db, op, msg in errors_for_db[:3]:
                console.print(f"    [{db}/{op}] {msg}")

    console.print()
    print_results(write_results, write_wall_clock)

    if write_errors:
        console.print(f"\n[yellow]Write errors: {len(write_errors)}[/yellow]")


if __name__ == "__main__":
    main()
