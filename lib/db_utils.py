"""Connection helpers for PostgreSQL, Elasticsearch, and Tsurugi DB."""
import os
import time
import sys
from typing import Any, Sequence

import tsurugi_dbapi as tsurugi

TSURUGI_ENDPOINT = os.getenv("TSURUGI_ENDPOINT", "tcp://localhost:12345")
PG_DSN = "postgresql://bench:bench@localhost:5432/benchmark"
ES_URL = "http://localhost:9200"


# ---------------------------------------------------------------------------
# Tsurugi
# ---------------------------------------------------------------------------

def make_connection(
    retries: int = 10,
    delay: float = 2.0,
    endpoint: str | None = None,
) -> tsurugi.Connection:
    """Connect to Tsurugi, retrying until the server is ready."""
    last_exc: Exception | None = None
    target_endpoint = endpoint or TSURUGI_ENDPOINT
    for attempt in range(1, retries + 1):
        try:
            # 300s: concurrent RTX scans over the 5M-row table can queue for
            # minutes at high concurrency — a 30s timeout aborts them spuriously.
            conn = tsurugi.connect(endpoint=target_endpoint, default_timeout=300)
            return conn
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                print(
                    f"  [{attempt}/{retries}] Tsurugi not ready ({exc}), retrying in {delay}s…",
                    file=sys.stderr,
                )
                time.sleep(delay)
    raise RuntimeError(f"Could not connect to Tsurugi after {retries} attempts") from last_exc


def execute_write(
    conn: tsurugi.Connection,
    sql: str,
    params: Sequence[Any] = (),
) -> float:
    """Execute a write (OCC) statement, commit, and return elapsed milliseconds."""
    t0 = time.monotonic()
    try:
        conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
        cur = conn.cursor()
        cur.execute(sql, params)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return (time.monotonic() - t0) * 1000


def execute_read(
    conn: tsurugi.Connection,
    sql: str,
    params: Sequence[Any] = (),
) -> tuple[list[Any], float]:
    """Execute a SELECT (RTX), commit to end the read txn, return (rows, elapsed_ms)."""
    t0 = time.monotonic()
    try:
        conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.RTX)
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall()
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return rows, (time.monotonic() - t0) * 1000


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------

def make_pg_connection(retries: int = 10, delay: float = 2.0):
    """Connect to PostgreSQL, retrying until ready. Returns a psycopg2 connection."""
    import psycopg2
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            conn = psycopg2.connect(PG_DSN)
            conn.autocommit = False
            return conn
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                print(
                    f"  [{attempt}/{retries}] PostgreSQL not ready ({exc}), retrying in {delay}s…",
                    file=sys.stderr,
                )
                time.sleep(delay)
    raise RuntimeError(f"Could not connect to PostgreSQL after {retries} attempts") from last_exc


# ---------------------------------------------------------------------------
# Elasticsearch
# ---------------------------------------------------------------------------

def make_es_client(retries: int = 10, delay: float = 2.0):
    """Return an Elasticsearch client, retrying until the cluster is healthy."""
    from elasticsearch import Elasticsearch
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            es = Elasticsearch(ES_URL, request_timeout=30)
            info = es.info()
            _ = info  # confirm connection works
            return es
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                print(
                    f"  [{attempt}/{retries}] Elasticsearch not ready ({exc}), retrying in {delay}s…",
                    file=sys.stderr,
                )
                time.sleep(delay)
    raise RuntimeError(f"Could not connect to Elasticsearch after {retries} attempts") from last_exc
