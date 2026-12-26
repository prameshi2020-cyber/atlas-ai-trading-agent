# ATLAS Phase G — Step 17: Retrieval Abstention Guard

Date: 2026-12-25
Status: Implemented; focused verification passed; full regression is running.

## Problem found

The deterministic retriever ranked matching tokens but had no minimum distinct-term requirement. A natural-language question about configuring a home Wi-Fi router produced unrelated finance and market entries because common words such as `a` and `to` appeared in the corpus. Repeated generic terms could also inflate field-overlap scores.

## Changes

- Added `min_matched_terms` to `search_knowledge`; it must be a positive integer and defaults to `1` to preserve the dashboard's broad one-word search behavior.
- Added a compact English stopword set to tokenization so articles, prepositions, and question scaffolding do not count as evidence of topical relevance.
- ResearchAdvisor and rendered LLM research context now require at least **two distinct non-stopword query terms** to match the corpus before curated entries are supplied.
- The offline retrieval benchmark uses the same two-term rule, ensuring its 41 positive cases test the actual research retrieval policy.
- Added regression tests for unrelated home-router and sourdough queries, repeated generic `market` tokens, dashboard single-term compatibility, invalid thresholds, and empty research context on weak overlap.

## Verification

- Focused knowledge/research/architecture suite: **44 passed in 17.46 seconds**.
- Benchmark: retained 41/41 expected top-1 results with the two-term rule (verified by the focused benchmark test).
- Static verification entrypoint (`scripts/verify_phase_g.ps1 -SkipFullTests`): **PHASE_G_VERIFICATION_OK**.
- Registry: valid, 30 entries / 51 sources, no unresolved or unreferenced IDs.
- Retrieval benchmark: **41/41 top-1**, Recall@3 100%, MRR 1.00, zero failures under the two-term research threshold.
- Source freshness: 42 current, 9 unknown, 0 stale, 0 needs-review, 0 future-dated.
- Compileall and `git diff --check`: passed; only existing LF/CRLF normalization warnings.
- Shadow DB read-only verification: SHA-256 unchanged (`2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`), integrity `ok`, zero FK violations.
- Canonical full repository regression after Step 17: **2,222 passed in 2,241.06 seconds**, exit code 0.
- Complete `scripts/verify_phase_g.ps1` run (tests + all static audits): **PHASE_G_VERIFICATION_OK**, exit code 0, total 2,249.77 seconds.

## Limitations

This is a simple lexical abstention guard, not semantic retrieval. It reduces one-token and stopword-driven false positives but cannot understand synonymy, negation, intent, or nuanced topical relevance. It does not alter dashboard search defaults or establish factual correctness of retrieved sources.

## Safety

**Advisory-only. Execution authority: none.** No database, collector, strategy, risk, broker, or execution behavior was changed.
