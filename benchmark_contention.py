"""
Hotspot contention benchmark — concurrent serializable read-modify-write.

Many threads race to transfer random amounts between a small, shared pool of
"accounts" (a classic hotspot: every transaction reads-then-writes rows that
many other concurrent transactions are also touching). Both engines run the
transaction at the strictest available isolation:

  - PostgreSQL : SERIALIZABLE, with application-level retry on 40001
                 (serialization_failure / could not serialize access)
  - Tsurugi    : OCC (its native, always-serializable transaction mode), with
                 application-level retry on CC_OCC_* conflicts

This is the shape of workload S-OCC engines like Tsurugi are explicitly
designed around: short transactions, heavy logical contention, correctness
under concurrency — rather than the large-scan / single-row-lookup workloads
in benchmark.py where a mature B-tree engine's raw speed dominates.

Metrics that matter here are not just latency/QPS but also:
  - commit rate vs. retry rate (how much work each engine wastes on conflicts)
  - whether the final balances are still consistent (serializability actually held)

Run:
    uv run python benchmark_contention.py
"""
import os
import random
import threading
import time
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor, as_completed

import psycopg2
import psycopg2.errors
import tsurugi_dbapi as tsurugi
from rich.console import Console
from rich.table import Table
from rich import box

from lib.db_utils import make_pg_connection, make_connection

console = Console()

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
#
# A SMALL account pool is the point: with N threads hammering ~ACCOUNTS rows,
# every transaction has a high chance of overlapping with several others in
# flight. This is what forces the engine's concurrency-control strategy to
# actually do work (lock waits / 2PL blocking / OCC validation-and-retry)
# rather than sailing through on disjoint keys.
ACCOUNTS = int(os.getenv("CONTENTION_ACCOUNTS", "20"))
STARTING_BALANCE = 1_000_000

CONTENTION_WORKERS = int(os.getenv("CONTENTION_WORKERS", "50"))
CONTENTION_ITERATIONS = int(os.getenv("CONTENTION_ITERATIONS", "100"))   # committed transfers per worker

MAX_RETRIES = int(os.getenv("CONTENTION_MAX_RETRIES", "200"))

TxnOutcome = namedtuple("TxnOutcome", ["committed_ms", "retries"])


# ---------------------------------------------------------------------------
# Schema setup (run once before the benchmark)
# ---------------------------------------------------------------------------

def setup_postgres(conn) -> None:
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS accounts")
        cur.execute(
            "CREATE TABLE accounts (id INT PRIMARY KEY, balance BIGINT NOT NULL)"
        )
        cur.executemany(
            "INSERT INTO accounts (id, balance) VALUES (%s, %s)",
            [(i, STARTING_BALANCE) for i in range(ACCOUNTS)],
        )
    conn.autocommit = False


def setup_tsurugi(conn) -> None:
    conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
    cur = conn.cursor()
    try:
        cur.execute("DROP TABLE IF EXISTS accounts")
        conn.commit()
    except Exception:
        conn.rollback()

    conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
    cur = conn.cursor()
    cur.execute("CREATE TABLE accounts (id INT PRIMARY KEY, balance BIGINT NOT NULL)")
    conn.commit()

    conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
    cur = conn.cursor()
    for i in range(ACCOUNTS):
        cur.execute("INSERT INTO accounts (id, balance) VALUES (?, ?)", (i, STARTING_BALANCE))
    conn.commit()


# ---------------------------------------------------------------------------
# Transaction bodies
# ---------------------------------------------------------------------------
#
# Both engines run the *same logical transaction*:
#   1. pick two distinct random accounts A, B
#   2. read both balances
#   3. transfer min(A.balance, random_amount) from A to B
#   4. commit
#
# On a serialization conflict, retry the whole transaction (including the
# random account choice — a fresh attempt, not a replay) up to MAX_RETRIES
# times. This mirrors how a real application would handle the equivalent of
# Postgres's 40001 / Tsurugi's CC_OCC_* errors.

_TSURUGI_CONFLICT_MARKERS = ("CC_OCC_", "CC_EXCEPTION", "serialization failed")


def _is_tsurugi_conflict(exc: Exception) -> bool:
    msg = str(exc)
    return any(marker in msg for marker in _TSURUGI_CONFLICT_MARKERS)


def _is_pg_conflict(exc: Exception) -> bool:
    return isinstance(exc, (psycopg2.errors.SerializationFailure, psycopg2.errors.TransactionRollbackError))


def run_transfer_postgres(conn) -> TxnOutcome:
    """One committed transfer on PostgreSQL under SERIALIZABLE, with retry-on-conflict."""
    retries = 0
    while True:
        a, b = random.sample(range(ACCOUNTS), 2)
        amount = random.randint(1, 1000)
        t0 = time.monotonic()
        try:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                cur.execute("SELECT balance FROM accounts WHERE id = %s", (a,))
                bal_a = cur.fetchone()[0]
                cur.execute("SELECT balance FROM accounts WHERE id = %s", (b,))
                _ = cur.fetchone()[0]

                xfer = min(amount, bal_a)
                cur.execute("UPDATE accounts SET balance = balance - %s WHERE id = %s", (xfer, a))
                cur.execute("UPDATE accounts SET balance = balance + %s WHERE id = %s", (xfer, b))
            conn.commit()
            return TxnOutcome((time.monotonic() - t0) * 1000, retries)
        except Exception as exc:
            conn.rollback()
            if _is_pg_conflict(exc) and retries < MAX_RETRIES:
                retries += 1
                continue
            raise


def run_transfer_tsurugi(conn) -> TxnOutcome:
    """One committed transfer on Tsurugi under OCC, with retry-on-conflict."""
    retries = 0
    while True:
        a, b = random.sample(range(ACCOUNTS), 2)
        amount = random.randint(1, 1000)
        t0 = time.monotonic()
        try:
            conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.OCC)
            cur = conn.cursor()
            cur.execute("SELECT balance FROM accounts WHERE id = ?", (a,))
            bal_a = cur.fetchone()[0]
            cur.execute("SELECT balance FROM accounts WHERE id = ?", (b,))
            _ = cur.fetchone()[0]

            xfer = min(amount, bal_a)
            cur.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?", (xfer, a))
            cur.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (xfer, b))
            conn.commit()
            return TxnOutcome((time.monotonic() - t0) * 1000, retries)
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            if _is_tsurugi_conflict(exc) and retries < MAX_RETRIES:
                retries += 1
                continue
            raise


# ---------------------------------------------------------------------------
# Worker / orchestration
# ---------------------------------------------------------------------------

class ContentionRunner:
    db_name: str

    def __init__(self) -> None:
        self._local = threading.local()

    def get_conn(self):
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = self._connect()
        return self._local.conn

    def _connect(self):
        raise NotImplementedError

    def teardown(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def transfer(self) -> TxnOutcome:
        raise NotImplementedError

    def total_balance(self) -> int:
        raise NotImplementedError


class PostgresContentionRunner(ContentionRunner):
    db_name = "PostgreSQL"

    def _connect(self):
        conn = make_pg_connection()
        conn.autocommit = False
        return conn

    def transfer(self) -> TxnOutcome:
        return run_transfer_postgres(self.get_conn())

    def total_balance(self) -> int:
        conn = self.get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT SUM(balance) FROM accounts")
            total = cur.fetchone()[0]
        conn.commit()
        return int(total)


class TsurugiContentionRunner(ContentionRunner):
    db_name = "Tsurugi"

    def _connect(self):
        return make_connection()

    def transfer(self) -> TxnOutcome:
        return run_transfer_tsurugi(self.get_conn())

    def total_balance(self) -> int:
        conn = self.get_conn()
        conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.RTX)
        cur = conn.cursor()
        cur.execute("SELECT SUM(balance) FROM accounts")
        total = cur.fetchone()[0]
        conn.commit()
        return int(total)


def _worker(runner: ContentionRunner, n_iterations: int, outcomes: list, errors: list) -> None:
    runner.get_conn()
    for _ in range(n_iterations):
        try:
            outcomes.append(runner.transfer())
        except Exception as exc:
            errors.append(str(exc)[:200])


def run_contention_benchmark(runner: ContentionRunner, workers: int, iterations: int):
    outcomes: list[TxnOutcome] = []
    errors: list[str] = []
    lock = threading.Lock()

    def safe_worker():
        local_outcomes: list[TxnOutcome] = []
        local_errors: list[str] = []
        _worker(runner, iterations, local_outcomes, local_errors)
        with lock:
            outcomes.extend(local_outcomes)
            errors.extend(local_errors)

    t_start = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(safe_worker) for _ in range(workers)]
        for fut in as_completed(futures):
            if exc := fut.exception():
                errors.append(f"worker crashed: {exc}")
    wall_clock = time.monotonic() - t_start

    return outcomes, errors, wall_clock


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def print_contention_results(rows: list[dict]) -> None:
    table = Table(title="Hotspot Contention — committed transfers", box=box.ROUNDED)
    table.add_column("DB", style="bold")
    table.add_column("Committed", justify="right")
    table.add_column("Errors", justify="right")
    table.add_column("QPS", justify="right")
    table.add_column("Avg (ms)", justify="right")
    table.add_column("P50 (ms)", justify="right")
    table.add_column("P99 (ms)", justify="right")
    table.add_column("Retries/txn", justify="right")
    table.add_column("Conserved?", justify="center")

    import pandas as pd
    for row in rows:
        lat = pd.Series(row["latencies_ms"])
        table.add_row(
            row["db"],
            f"{row['committed']:,}",
            f"{row['errors']:,}",
            f"{row['qps']:,.1f}",
            f"{lat.mean():.2f}",
            f"{lat.quantile(0.50):.2f}",
            f"{lat.quantile(0.99):.2f}",
            f"{row['avg_retries']:.2f}",
            "[green]yes[/green]" if row["conserved"] else "[red]NO[/red]",
        )
    console.print(table)


def main() -> None:
    console.print(
        f"\n[bold]Hotspot contention benchmark[/bold] — "
        f"{ACCOUNTS} shared accounts, {CONTENTION_WORKERS} workers x "
        f"{CONTENTION_ITERATIONS} committed transfers each\n"
    )
    console.print(
        "[dim]Every transaction reads two random accounts from a small shared "
        "pool, then writes both back -- the classic hotspot read-modify-write "
        "pattern. Both engines run it at their strictest serializable mode "
        "(PostgreSQL: SERIALIZABLE + retry-on-40001, Tsurugi: native OCC + "
        "retry-on-CC_OCC_*). This is the shape of workload S-OCC engines are "
        "designed to win: short, heavily-contended transactions where "
        "correctness has a real cost. See README.md for context.[/dim]\n"
    )

    expected_total = ACCOUNTS * STARTING_BALANCE
    result_rows = []

    for runner_cls, setup_fn in (
        (PostgresContentionRunner, setup_postgres),
        (TsurugiContentionRunner, setup_tsurugi),
    ):
        runner = runner_cls()
        console.print(f"[bold]{runner.db_name}[/bold]")
        console.print("  Setting up accounts table…", end=" ")
        setup_fn(runner.get_conn())
        console.print("done.")

        outcomes, errors, wall_clock = run_contention_benchmark(
            runner, CONTENTION_WORKERS, CONTENTION_ITERATIONS
        )
        committed = len(outcomes)
        total_retries = sum(o.retries for o in outcomes)
        avg_retries = (total_retries / committed) if committed else 0.0
        qps = committed / wall_clock if wall_clock > 0 else 0.0

        final_total = runner.total_balance()
        conserved = (final_total == expected_total)

        console.print(
            f"  Finished in {wall_clock:.1f}s — {committed:,} committed "
            f"({len(errors)} errors, {total_retries:,} total retries, "
            f"{avg_retries:.2f} retries/txn avg)"
        )
        console.print(
            f"  Conservation check: total balance = {final_total:,} "
            f"(expected {expected_total:,}) "
            + ("[green]OK[/green]" if conserved else "[red]MISMATCH -- non-serializable anomaly![/red]")
        )

        result_rows.append({
            "db": runner.db_name,
            "committed": committed,
            "errors": len(errors),
            "qps": qps,
            "latencies_ms": [o.committed_ms for o in outcomes],
            "avg_retries": avg_retries,
            "conserved": conserved,
        })

        if errors[:3]:
            for e in errors[:3]:
                console.print(f"  [yellow]error sample: {e}[/yellow]")

        console.print()

    console.rule("[bold]Results[/bold]")
    print_contention_results(result_rows)


if __name__ == "__main__":
    main()
