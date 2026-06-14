"""Load data/logs.jsonl into PostgreSQL, Elasticsearch, and Tsurugi DB."""
import json
import sys
from pathlib import Path

import psycopg2
import psycopg2.extras
import tsurugi_dbapi as tsurugi
from elasticsearch import helpers as es_helpers
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeElapsedColumn

from lib.db_utils import (
    make_connection,
    make_pg_connection,
    make_es_client,
)

DATA_DIR = Path(__file__).parent / "data"
JSONL_PATH = DATA_DIR / "logs.jsonl"
IDS_PATH = DATA_DIR / "loaded_ids.json"

BATCH_SIZE_PG = 5_000
# Tsurugi supports multi-row INSERT ... VALUES (..),(..) — batching many rows
# per statement plus many statements per OCC commit cuts per-row round-trip
# overhead by orders of magnitude at 10M-row scale.
TSURUGI_ROWS_PER_STMT = 500
# Smaller commit batches keep the un-GC'd version backlog bounded — important
# under the 4GB research memory cap (epoch GC lags sustained bulk writes).
TSURUGI_ROWS_PER_TXN = 5_000
BATCH_SIZE_ES = 2_000

# Point-lookup ID pool: sample 1 in N ids while streaming (100k ids at 10M rows).
ID_SAMPLE_EVERY = 100

console = Console()


def iter_records():
    """Stream records from JSONL one at a time — the 10M-row file is ~2GB of
    JSON and must never be materialized as a Python list on this host."""
    with JSONL_PATH.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def count_records() -> int:
    n = 0
    with JSONL_PATH.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                n += 1
    return n


def load_records():
    """Backwards-compatible alias — now returns the streaming iterator."""
    return iter_records()


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------

def ingest_postgres(records=None) -> None:
    console.rule("[bold blue]PostgreSQL[/bold blue]")
    if records is None:
        records = iter_records()
    conn = make_pg_connection()
    cur = conn.cursor()

    cur.execute("DROP TABLE IF EXISTS logs")
    conn.commit()

    cur.execute("""
        CREATE TABLE logs (
            id            UUID PRIMARY KEY,
            ts            TIMESTAMPTZ NOT NULL,
            amount        NUMERIC(12, 2) NOT NULL,
            message_text  TEXT NOT NULL
        )
    """)
    cur.execute("CREATE INDEX ON logs (amount)")
    cur.execute("CREATE INDEX ON logs (ts)")
    cur.execute(
        "CREATE INDEX ON logs USING GIN(to_tsvector('english', message_text))"
    )
    conn.commit()
    console.print("  Schema created with amount + ts + GIN FTS indexes.")

    with Progress(
        SpinnerColumn(), TextColumn("[progress.description]{task.description}"),
        BarColumn(), TextColumn("{task.completed:,.0f}"),
        TimeElapsedColumn(), console=console,
    ) as progress:
        task = progress.add_task("Inserting…", total=None)
        batch: list[tuple] = []
        for r in records:
            batch.append((r["id"], r["timestamp"], r["amount"], r["message_text"]))
            if len(batch) >= BATCH_SIZE_PG:
                psycopg2.extras.execute_values(
                    cur,
                    "INSERT INTO logs (id, ts, amount, message_text) VALUES %s",
                    batch,
                    page_size=BATCH_SIZE_PG,
                )
                conn.commit()
                progress.advance(task, len(batch))
                batch = []
        if batch:
            psycopg2.extras.execute_values(
                cur,
                "INSERT INTO logs (id, ts, amount, message_text) VALUES %s",
                batch,
                page_size=BATCH_SIZE_PG,
            )
            conn.commit()
            progress.advance(task, len(batch))

    cur.execute("SELECT COUNT(*) FROM logs")
    count = cur.fetchone()[0]
    conn.close()
    console.print(f"  [green]Done.[/green] Rows in table: [cyan]{count:,}[/cyan]")


# ---------------------------------------------------------------------------
# Elasticsearch
# ---------------------------------------------------------------------------

def ingest_elasticsearch(records=None) -> None:
    console.rule("[bold yellow]Elasticsearch[/bold yellow]")
    if records is None:
        records = iter_records()
    es = make_es_client()

    if es.indices.exists(index="logs"):
        es.indices.delete(index="logs")
        console.print("  Dropped existing 'logs' index.")

    es.indices.create(
        index="logs",
        settings={"number_of_shards": 1, "number_of_replicas": 0},
        mappings={
            "properties": {
                "id":           {"type": "keyword"},
                "timestamp":    {"type": "date"},
                "amount":       {"type": "float"},
                "message_text": {"type": "text"},
            }
        },
    )
    console.print("  Index created.")

    def _doc_gen():
        for r in records:
            yield {
                "_index": "logs",
                "_id": r["id"],
                "_source": {
                    "id":           r["id"],
                    "timestamp":    r["timestamp"],
                    "amount":       r["amount"],
                    "message_text": r["message_text"],
                },
            }

    with Progress(
        SpinnerColumn(), TextColumn("[progress.description]{task.description}"),
        BarColumn(), TextColumn("{task.completed:,.0f}"),
        TimeElapsedColumn(), console=console,
    ) as progress:
        task = progress.add_task("Bulk indexing…", total=None)
        success = 0
        for ok, info in es_helpers.streaming_bulk(
            es, _doc_gen(), chunk_size=BATCH_SIZE_ES, raise_on_error=False
        ):
            if ok:
                success += 1
            else:
                console.print(f"  [red]ES error:[/red] {info}")
            progress.advance(task, 1)

    es.indices.refresh(index="logs")
    count = es.count(index="logs")["count"]
    console.print(f"  [green]Done.[/green] Documents indexed: [cyan]{count:,}[/cyan]")


# ---------------------------------------------------------------------------
# Tsurugi
# ---------------------------------------------------------------------------

def _tsq(s: str) -> str:
    """Escape a string literal for Tsurugi SQL."""
    return s.replace("'", "''")


def ingest_tsurugi(records=None) -> None:
    console.rule("[bold magenta]Tsurugi DB[/bold magenta]")
    if records is None:
        records = iter_records()
    conn = make_connection()

    # DDL — each statement is its own OCC transaction
    for ddl in [
        "DROP TABLE IF EXISTS logs",
        """CREATE TABLE logs (
            id            VARCHAR(36) PRIMARY KEY,
            ts            VARCHAR(30) NOT NULL,
            amount        DOUBLE NOT NULL,
            message_text  VARCHAR(1000) NOT NULL
        )""",
        "CREATE INDEX idx_logs_amount ON logs (amount)",
        "CREATE INDEX idx_logs_ts ON logs (ts)",
    ]:
        conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
        cur = conn.cursor()
        cur.execute(ddl)
        conn.commit()
    console.print("  Schema created with amount index.")

    # Multi-row INSERT (Tsurugi supports VALUES (..),(..)) — hundreds of rows
    # per statement, many statements per OCC commit. This replaces the old
    # one-row-per-execute loop that took hours at 10M-row scale.
    with Progress(
        SpinnerColumn(), TextColumn("[progress.description]{task.description}"),
        BarColumn(), TextColumn("{task.completed:,.0f}"),
        TimeElapsedColumn(), console=console,
    ) as progress:
        task = progress.add_task("Inserting…", total=None)

        conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
        cur = conn.cursor()

        stmt_buf: list[str] = []
        rows_in_txn = 0

        def _flush_stmt():
            nonlocal rows_in_txn
            if not stmt_buf:
                return
            cur.execute(
                "INSERT INTO logs (id, ts, amount, message_text) VALUES "
                + ",".join(stmt_buf)
            )
            rows_in_txn += len(stmt_buf)
            progress.advance(task, len(stmt_buf))
            stmt_buf.clear()

        for r in records:
            text = _tsq(r["message_text"][:999])
            stmt_buf.append(
                f"('{r['id']}', '{r['timestamp']}', {float(r['amount'])!r}, '{text}')"
            )
            if len(stmt_buf) >= TSURUGI_ROWS_PER_STMT:
                _flush_stmt()
                if rows_in_txn >= TSURUGI_ROWS_PER_TXN:
                    conn.commit()
                    conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
                    cur = conn.cursor()
                    rows_in_txn = 0

        _flush_stmt()
        conn.commit()

    conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.RTX)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM logs")
    count = cur.fetchone()[0]
    conn.commit()
    conn.close()
    console.print(f"  [green]Done.[/green] Rows in table: [cyan]{count:,}[/cyan]")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Idempotency helpers — used by run_benchmarks.py to skip a multi-minute
# re-ingest when a database already holds the dataset.
# ---------------------------------------------------------------------------

def pg_row_count() -> int | None:
    try:
        conn = make_pg_connection(retries=1)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM logs")
            n = cur.fetchone()[0]
        conn.close()
        return int(n)
    except Exception:
        return None


def es_row_count() -> int | None:
    try:
        es = make_es_client(retries=1)
        if not es.indices.exists(index="logs"):
            return None
        return int(es.count(index="logs")["count"])
    except Exception:
        return None


def tsurugi_row_count() -> int | None:
    try:
        conn = make_connection(retries=1)
        conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.RTX)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM logs")
        n = cur.fetchone()[0]
        conn.commit()
        conn.close()
        return int(n)
    except Exception:
        return None


# The benchmark dataset size = line count of logs.jsonl (computed lazily and
# cached). Benchmarks may leave extra rows behind (write tests insert new
# rows), so "already loaded" means count >= this.
_expected_rows: int | None = None


def expected_rows() -> int:
    global _expected_rows
    if _expected_rows is None:
        _expected_rows = count_records()
    return _expected_rows


def ensure_ingested(db_name: str) -> None:
    """Ingest the dataset into `db_name` only if it isn't already loaded."""
    count_fn, ingest_fn = {
        "PostgreSQL": (pg_row_count, ingest_postgres),
        "Elasticsearch": (es_row_count, ingest_elasticsearch),
        "Tsurugi": (tsurugi_row_count, ingest_tsurugi),
    }[db_name]
    n = count_fn()
    if n is not None and n >= expected_rows():
        console.print(f"  [dim]{db_name} already holds {n:,} rows — skipping ingest.[/dim]")
        return
    console.print(f"  [yellow]{db_name} has {n if n is not None else 'no'} rows — ingesting dataset…[/yellow]")
    ingest_fn(iter_records())


TS_BOUNDS_PATH = DATA_DIR / "ts_bounds.json"


def write_id_sample() -> int:
    """Stream the JSONL once, sampling every ID_SAMPLE_EVERY-th id for the
    point-lookup pool, and recording the dataset's min/max timestamp (used by
    the time-series window queries)."""
    ids = []
    ts_min = ts_max = None
    for i, r in enumerate(iter_records()):
        if i % ID_SAMPLE_EVERY == 0:
            ids.append(r["id"])
        ts = r["timestamp"]
        if ts_min is None or ts < ts_min:
            ts_min = ts
        if ts_max is None or ts > ts_max:
            ts_max = ts
    IDS_PATH.write_text(json.dumps(ids))
    TS_BOUNDS_PATH.write_text(json.dumps({"min": ts_min, "max": ts_max}))
    return len(ids)


def main() -> None:
    if not JSONL_PATH.exists():
        console.print(
            f"[red]Error:[/red] {JSONL_PATH} not found. Run [bold]generate_data.py[/bold] first."
        )
        sys.exit(1)

    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--only", choices=["pg", "es", "tsurugi", "ids"], default=None,
        help="ingest a single target (or just regenerate the id sample)",
    )
    args = parser.parse_args()

    if args.only in (None, "pg"):
        ingest_postgres(iter_records())
    if args.only in (None, "es"):
        ingest_elasticsearch(iter_records())
    if args.only in (None, "tsurugi"):
        ingest_tsurugi(iter_records())

    n = write_id_sample()
    console.print(f"\n[bold green]All done.[/bold green] Saved {n:,} sampled IDs → {IDS_PATH}")


if __name__ == "__main__":
    main()
