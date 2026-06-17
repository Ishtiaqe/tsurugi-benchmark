# Publication Readiness Feedback: Tsurugi Research Report

**Prepared for:** Ishtiaqe Hanif  
**Date:** June 14, 2026  
**Report:** Tsurugi DB vs. PostgreSQL vs. Elasticsearch: An Empirical Evaluation for AI-Chat, Sensor-Telemetry, and Real-Time Monitoring Workloads

---

## Executive Summary

**Is it publication-ready?** Yes, with the right venue chosen.

The research is rigorous, reproducible, and honestly grounded in production constraints. However, the findings are unsurprising (a 2-year-old NEDO project underperforms 30-year-old incumbents), so publication success depends on targeting a **systems/tools venue** rather than traditional database conferences, and framing the contribution around **methodology, reproducibility, and engineering insights** rather than algorithmic novelty.

---

## Strengths

### 1. Rigorous methodology
- **Fair protocol:** Equal resources (4 GB per engine), one engine resident at a time, identical worker counts and operation mixes across all three databases.
- **Transparent design:** You document deviations, fairness choices, and why (e.g., TCP vs. IPC for Tsurugi; FTS index unavailability).
- **Threats to validity:** §7 discloses limitations (single host, 12-worker concurrency, Python driver overhead for W3–W5) without defensiveness.

### 2. Reproducible research
- **Public code and data:** https://github.com/Ishtiaqe/tsurugi-benchmark with harness inventory, Docker compose configs, and generation scripts.
- **Master run log:** `benchmark_results/research_run_2026-06-11.log` backs every number; readers can verify or re-run at their own scale.
- **Clear reproduction steps:** Appendix A (now with git clone instructions) is executable.

This is rare in database evaluation papers and significantly strengthens credibility.

### 3. Honest negative findings
- **OOM kills aren't hidden** — they're measured, analyzed, and presented as failures (F2, F5).
- **Memory amplification is documented** — ~12× RAM/row isn't excused as "tunable" when it's architectural.
- **Systemic disadvantages are systemic** — §6.2a doesn't blame Tsurugi's immaturity as a fluke; it's presented as a real cost of adoption.

Negative findings—when honest—are more credible than cherry-picked wins.

### 4. Systemic analysis beyond micro-benchmarks
The operational findings (F1–F9) are the paper's strongest differentiator:
- **Driver ecosystem fragmentation** (F6): Python → Rust FFI → C ABI → Java protocol is a real tax on production development.
- **SQL non-compliance** (F8): Missing `DISTINCT FROM`, `FILTER`, FTS; every query layer (ORM, migration tool) needs Tsurugi-aware code.
- **Documentation gaps** (F9): "to be written" sections and undocumented behaviors that turned setup into "source code research."

These are invisible in throughput tables but **visible in engineering velocity and maintenance cost**. This analysis is valuable to practitioners (platform teams, database engineers) making adoption decisions.

### 5. Grounded in a real production question
This isn't a lab exercise: "Should Maira adopt Tsurugi?" is a concrete business question with real constraints (Python monorepo, microservices, millions of rows, per-second ingestion). That grounding makes the work feel authentic and the verdicts justified, not arbitrary.

### 6. Well-written and structured
- Standard academic format (abstract, intro, methodology, results, discussion, threats, references).
- Clear prose; technical language is precise without jargon.
- Figures and tables are well-labeled and easy to interpret.
- Narrative flow: you guide readers through the evaluation, not just dump results.

---

## Challenges for Publication

### 1. Limited algorithmic or architectural novelty
The conclusion—Tsurugi loses to PostgreSQL on absolute performance—is somewhat unsurprising given:
- Tsurugi shipped ~2 years ago (first public release September 2023).
- PostgreSQL has 30+ years of hardening, wide ecosystem, and mature operations.
- The 4 GB memory cap stresses an in-memory engine; disk-based engines degrade more gracefully.

**This is not a flaw**, but it matters for venue selection. Top-tier database conferences (SIGMOD, VLDB) expect novel insights into *how* or *why* systems work, not just confirmation that new systems aren't ready yet. This paper provides the latter.

### 2. Venue mismatch with traditional database conferences
A traditional database research conference expects:
- A novel algorithm, protocol, or architecture (e.g., "a new concurrency control method").
- Theoretical contributions or insights that others can build on.
- Results that contradict or extend prior work in surprising ways.

This paper is an **empirical systems evaluation**, which is valuable but different. Better homes:

| Venue | Fit | Audience |
|---|---|---|
| **VLDB Demo/Resource Track** | ⭐⭐⭐ Excellent | Database practitioners, infrastructure teams, tool builders |
| **OSDI/ATC workshops** | ⭐⭐⭐ Excellent | Systems engineers, reliability/SRE, platform teams |
| **ACM Queue** | ⭐⭐⭐ Excellent | Practitioners, tech leads, engineering managers |
| **USENIX ;login:** | ⭐⭐ Good | Systems administrators, platform ops, database ops |
| **SIGMOD/VLDB main track** | ⭐ Difficult | Targets novelty; your insights matter but fit is forced |

### 3. Maira-centric framing
The paper's embedded context (Maira's microservices, Gigalogy's internal platform, "maira-api" service names) reads as an **internal case study** rather than a general research contribution. This is authentic but limits audience appeal.

**For publication, generalize slightly:**
- Replace "Maira" with "a Python microservices platform" or "an AI-chat recommendation system."
- Rename W-chat, W-sensor, W-grid to generic archetypes: "Multi-user read-heavy OLTP," "High-throughput write streams," "Contended real-time analytics."
- Keep the specific numbers and analysis; just strip the company name.

This takes 30 minutes and broadens the perceived relevance without changing the science.

### 4. Complexity of reproduction
Reproducibility is a strength, but the barrier to entry is high:
- Requires Docker + docker-compose.
- Requires three language toolchains: Python (uv), Rust (cargo), Java (Maven or Gradle for IPC harness).
- Full suite takes hours; no "quick smoke test" for reviewers to validate locally in 5 minutes.

**Impact:** Reviewers may trust your results but skip hands-on verification, weakening the reproducibility claim. A minimal version (1M rows, single workload W1) running in ~5 min would help.

---

## Specific Recommendations

### Before submission:

1. **Generalize audience** (30 min, high impact)
   - Replace "Maira" → "a Python microservices platform"
   - Replace "Gigalogy" → "a company" or leave as-is if company approval is obtained
   - Generalize workload names (W-chat → "multi-user read-heavy OLTP", etc.)
   - Keep all numbers and analysis unchanged

2. **Add quick-start smoke test** (Appendix B, 1 hour, medium impact)
   ```bash
   # Minimal reproduction: 10k rows, single W1 query, ~2 minutes
   docker compose up -d
   NUM_RECORDS=10000 uv run python generate_data.py
   uv run python ingest.py
   READ_WORKERS=4 ITERATIONS_PER_THREAD=10 uv run python benchmark.py
   docker compose down -v
   ```
   Include expected output ranges so reviewers know if their run succeeded.

3. **Verify clean reproduction** (1 hour testing)
   - Clone the repo fresh on a test machine.
   - Run through Appendix A from scratch.
   - Confirm no hardcoded paths, environment assumptions, or missing dependencies.
   - Document any prerequisites (Docker version, kernel version, Python 3.12+).

4. **Consider a 2-page extended abstract** for conferences with abstract-track submissions
   - Focus on the three research questions and their answers.
   - Lead with the methodology (fair protocol).
   - Conclude with the systemic findings (F1–F9) as the take-home.
   - Include the GitHub link prominently.

### For framing in the submission:

**Title suggestion** (if you keep the current one):  
No change needed; it's clear and appropriately scoped.

**Abstract positioning:**  
Lead with the *question* (not just the answer): "Can Tsurugi outperform PostgreSQL or Elasticsearch on modern OLTP and analytical workloads?" Then the methodology, then the findings. This sets up the reader for a practical evaluation, not a surprise.

**Contribution statement** (add to intro):  
"We contribute: (1) a reproducible benchmarking methodology for equal-resource database comparisons, (2) a public harness bridging native Rust, Java, and Python clients for fair latency measurement, and (3) a systemic analysis of adoption costs (driver fragmentation, SQL non-compliance, documentation gaps) beyond throughput tables."

This frames the value as *methodology + reproducibility + practical insights*, not just performance numbers.

---

## Recommendation: Publication Path

### Best fit: **VLDB Demo or Resource Track**
- Explicitly welcomes systems evaluation papers, reproducible research, and public artifacts.
- Reaches database practitioners and infrastructure teams who will act on the findings.
- Review bar is "solid empirical work with public code," not "novel algorithm."
- Timeline: typically 2–3 month review cycles; next deadline likely Aug/Sept 2026.

### Strong secondary: **ACM Queue (technical article)**
- Shorter timeline (6–8 weeks for technical article publication).
- Reaches platform engineers, database ops, and tech leads who make adoption decisions.
- Format: 3000–5000 words; allows narrative flow and systems thinking that a conference paper doesn't.
- This is where practitioners actually *read* and *act on* research.

### Also consider: **Tsurugi community venues**
- Does NEDO or the Tsurugi project host a conference or workshop? (Given NEDO funding, there may be a Japanese or international forum.)
- A Tsurugi-specific venue might welcome this as the first independent empirical evaluation of their shipped system.

### Difficult but possible: **SIGMOD/VLDB main track**
- Reframe the contribution: "A methodology for benchmarking emerging in-memory databases under production constraints" or "How SQL dialect fragmentation taxes database adoption in microservices."
- Position Shirakami's design claims as the hypothesis; your empirical evaluation tests them end-to-end (not just the CC protocol in isolation).
- This positions you as extending [3] (Kambayashi et al.), not just repeating it.
- Risk: Reviewers may still feel this is "we tried a new system and it wasn't ready," which is true but less exciting than novel science.

---

## Strengths Summary for Reviewers

If I were reviewing this, I would highlight:

| Dimension | Rating | Why |
|---|---|---|
| **Methodology** | ⭐⭐⭐⭐⭐ | Fair protocol; reproducible; transparent about constraints |
| **Reproducibility** | ⭐⭐⭐⭐⭐ | Public code, master log, detailed steps |
| **Scope** | ⭐⭐⭐⭐ | Five workloads across three engines; good coverage of design claims |
| **Honesty** | ⭐⭐⭐⭐⭐ | OOM kills, failures, and limitations are disclosed, not hidden |
| **Systemic insight** | ⭐⭐⭐⭐⭐ | Operational findings (F1–F9) are as valuable as throughput tables |
| **Practical relevance** | ⭐⭐⭐⭐⭐ | Grounded in a real adoption decision; verdict is actionable |
| **Novelty** | ⭐⭐ | Expected conclusion (new ≠ ready); value is in *how* and *why* |
| **Writing quality** | ⭐⭐⭐⭐⭐ | Clear, well-structured, readable |

**Reject reasons I'd expect:** "Unsurprising findings; limited novelty; more of a systems evaluation than database research."  
**Accept reasons:** "Rigorous methodology, public artifacts, reproducible, valuable for practitioners, honest negative findings, systemic analysis beyond throughput."

---

## Final Thoughts

This is **solid empirical work that deserves publication**. The findings may not be shocking, but the *process* is credible and the *insights* are actionable. You've built a reusable harness, identified real engineering gaps in an emerging system, and done the work honestly. That's valuable to infrastructure teams and database practitioners.

The key is **venue choice**: systems/tools/industry conferences and publications will welcome this; pure database research conferences may find it outside their scope. Lean into what makes this special—reproducibility, systemic analysis, and practical grounding—and you'll find a good home.

Go for it. 🚀
