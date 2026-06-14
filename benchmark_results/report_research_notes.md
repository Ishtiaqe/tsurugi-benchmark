# Research notes — why Tsurugi was created (sources for the final report)

## Origin
- Developed by NEC + Nautilus Technologies under Japan's NEDO program
  ("Technology Development for High-Efficiency and High-Speed Processing AI
  Chips and Next-Generation Computing"); project began 2018, first public
  release 2023. Positioned as Japan's first fully domestic open-source RDBMS.
- Motivation: existing RDBMSs (PostgreSQL/MySQL lineage) were architected for
  the disk-bound, few-core hardware of the 1980s-2000s. Tsurugi was designed
  from scratch for **many-core CPUs and large RAM**, with performance that
  *increases* with core count.

## Stated design goals (project-tsurugi/tsurugidb README)
1. Designed for a many-core / in-memory environment
2. Ensuring consistency (full serializability)
3. Simultaneous use of multiple interfaces (SQL + KVS, etc.)
4. Component-based architecture
5. **Excellence in batch processing and long transactions** — the headline
   differentiator: run heavy batch jobs *concurrently* with high-throughput
   online transactions on the same database "without compromise"
6. Open-source development

## Concurrency control (Shirakami, arXiv 2303.18142)
- Hybrid protocol: **Shirakami-OCC** (based on Silo) for short transactions +
  **Shirakami-LTX** (multiversion) for long read-write transactions,
  integrated via write-preservation and epoch-based synchronization.
- Paper-reported results vs PostgreSQL: **19.7x lower latency** on a
  telecom-billing hotspot batch workload; 5.6x on bill-of-materials — i.e.,
  workloads mixing long batch transactions with contended online writes.
- RTX (read-only snapshot transactions) never block or get blocked by writes.

## What Tsurugi is NOT designed for
- It has **no full-text-search engine** (LIKE = full scan).
- It is **fully in-memory**: dataset + transaction state must fit in RAM.
- Young ecosystem (v1.x, 2023-), few drivers (Java Tsubakuro, Rust core,
  Python DB-API), no mature replication/HA story comparable to PG/ES.

## Sources
- https://github.com/project-tsurugi/tsurugidb
- https://arxiv.org/abs/2303.18142 (Shirakami paper)
- https://www.nedo.go.jp/news/press/AA5_101671.html (NEDO press release)
- https://xtech.nikkei.com/atcl/nxt/column/18/02606/100500001/ (why batch-strong)
- https://www.tsurugidb.com/
