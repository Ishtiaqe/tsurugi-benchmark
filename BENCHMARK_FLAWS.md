# Critical Flaws in Benchmark Comparison

## Summary
Tsurugi is underperforming due to **missing indexes and schema type mismatches** that unfairly disadvantage it against PostgreSQL and Elasticsearch. These are not architectural flaws but rather configuration issues that significantly impact query performance.

---

## Critical Flaw #1: Missing Indexes on Tsurugi

### The Problem
PostgreSQL creates two critical indexes:
```sql
CREATE INDEX ON logs (amount)
CREATE INDEX ON logs USING GIN(to_tsvector('english', message_text))
```

**Tsurugi creates NO indexes.** This means:
- Queries with `WHERE amount > 100` must do full table scans (10M rows)
- No full-text search capability at all
- Direct performance handicap vs PostgreSQL

### Impact
- `SELECT COUNT(*), AVG(amount) FROM logs WHERE amount > 100` is extremely slow on Tsurugi (table scan vs index scan)
- FTS benchmarks would fail completely on Tsurugi
- Large scan benchmark times are artificially inflated

### File Location
- `ingest.py:165-183` (ingest_tsurugi function)
- Missing: Index creation after table creation

### Fix Required
Add after CREATE TABLE:
```python
cur.execute("CREATE INDEX ON logs (amount)")
# FTS index - may not be directly supported, skip for now but test
```

---

## Critical Flaw #2: Schema Type Mismatches

### The Problem

| Column | PostgreSQL | Tsurugi | Impact |
|--------|-----------|---------|--------|
| `id` | UUID (proper type) | VARCHAR(36) (string) | String comparison overhead |
| `ts` | TIMESTAMPTZ (timestamp) | VARCHAR(30) (string) | No timestamp semantics, string comparison only |
| `amount` | NUMERIC(12,2) (fixed precision) | DOUBLE (floating point) | Different precision; potential precision issues |
| `message_text` | TEXT (unlimited) | VARCHAR(1000) (limited) | Limits text field, may truncate data |

### Impact on Queries
1. **Type casting overhead**: Tsurugi may need to cast VARCHAR to numeric types for comparison
2. **Index utilization**: VARCHAR(36) for UUID is inefficient for indexing and comparison
3. **Query optimizer**: May not recognize that `VARCHAR(30)` timestamp can be indexed
4. **Precision issues**: DOUBLE vs NUMERIC could lead to floating-point comparison errors

### File Location
- `ingest.py:172-177` (Tsurugi CREATE TABLE statement)

### Fix Required
```sql
CREATE TABLE logs (
    id            CHAR(36) PRIMARY KEY,  -- or proper UUID if Tsurugi supports it
    ts            TIMESTAMP NOT NULL,     -- proper timestamp type
    amount        DECIMAL(12, 2) NOT NULL, -- proper decimal type
    message_text  VARCHAR(1000) NOT NULL
)
```

---

## Critical Flaw #3: Transaction Overhead per Query

### The Problem
Every Tsurugi query wraps in a full transaction:

```python
def large_scan(self) -> float:
    conn = self.get_conn()
    t0 = time.monotonic()
    conn.transaction_option = tsurugi.TransactionOption(tsurugi.TransactionType.RTX)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*), AVG(amount) FROM logs WHERE amount > 100")
    cur.fetchone()
    conn.commit()  # <-- COMMIT overhead per query
    return (time.monotonic() - t0) * 1000
```

PostgreSQL's queries don't explicitly set transaction options:
```python
def large_scan(self) -> float:
    conn = self.get_conn()
    t0 = time.monotonic()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*), AVG(amount) FROM logs WHERE amount > 100")
    cur.fetchone()
    return (time.monotonic() - t0) * 1000
```

### Impact
- Explicit `conn.commit()` after every query adds network round-trip overhead
- Transaction setup/teardown per operation (RTX initialization)
- Fair comparison would use auto-commit or implicit transaction semantics

### Files
- `benchmark_scale.py:196-200`, `203-210`
- `benchmark_strengths.py` (similar pattern throughout)

### Fix Required
Either:
1. Disable explicit commits for read-only queries (use autocommit if available)
2. Apply same pattern to PostgreSQL for fair comparison
3. Document this as a protocol difference and report metrics separately

---

## Critical Flaw #4: Connection Management Inconsistency

### The Problem
Tsurugi's `TsurugiScaleRunner.get_conn()` uses thread-local storage that may be:
1. Creating new connections on each thread (overhead)
2. Not properly reusing connections
3. Not using connection pooling like other databases might

### Impact
- Unmeasured connection setup/teardown overhead
- Unfair comparison if Elasticsearch/PostgreSQL have connection pooling

### File Location
- `benchmark_scale.py:83-92` (ScaleRunner base class)

### Fix Required
Verify connection pooling is consistent across all drivers, or document the difference.

---

## Critical Flaw #5: Missing Query Pattern Analysis

### The Problem
Tsurugi queries may not be using optimal execution patterns:

1. **Point lookup** uses column selection that may not be optimal:
   ```sql
   SELECT id, ts, amount, message_text FROM logs WHERE id = ?
   ```
   - Selecting 4 columns when only id is needed
   - Tsurugi's optimizer may be different

2. **Batch insert** pattern:
   ```python
   for r in records:
       cur.execute("INSERT INTO logs ...")
   ```
   - Individual insert statements (even batched)
   - PostgreSQL uses bulk insert (`execute_values`)
   - Elasticsearch uses streaming bulk API

### Impact
- Different insertion patterns mean different performance characteristics
- Not a fair comparison of database capabilities

---

## Summary of Required Fixes

| Issue | Severity | Component | Fix |
|-------|----------|-----------|-----|
| Missing amount index | **CRITICAL** | ingest.py | Add INDEX creation |
| Schema type mismatches | **CRITICAL** | ingest.py | Change VARCHAR to proper types |
| Transaction per query | **HIGH** | benchmark_*.py | Use autocommit or match across DBs |
| Query patterns | **MEDIUM** | benchmark_*.py | Standardize query patterns |
| Connection pooling | **MEDIUM** | benchmark_scale.py | Verify consistency |

---

## Testing Strategy

1. **Fix indexes first** - This is the most likely culprit for poor performance
2. **Verify schema types** - Run benchmark and compare before/after
3. **Profile transactions** - Measure commit overhead vs query time
4. **Standardize patterns** - Apply same bulk insert/connection patterns to all DBs
5. **Re-run full suite** - Compare Tsurugi performance with fixes applied

---

## Why Tsurugi is Underperforming

The combination of these factors creates a compounding performance penalty:

1. **No index** = full table scan (100-1000x slower)
2. **Type casting** = optimizer can't use indexes efficiently even if they existed
3. **Per-query commits** = adds network overhead not present in other DBs
4. **Different patterns** = bulk insert vs individual inserts affects throughput comparison

**Expected impact:** 5-50x slowdown just from missing index on amount-filtered queries.
