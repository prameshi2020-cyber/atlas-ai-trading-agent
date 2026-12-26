# Phase G / Step 31 — Evidence Closure, Advisor Evaluation, and Health Report

Date: 2026-12-26

## Claim-support closure

Reviewed the four claims that were still explicitly marked not_reviewed:

- Stop orders may execute materially away from the stop price in volatile markets. FINRA supports the general market-order slippage mechanism; this is partial support only and is not generalized as a crypto-venue execution guarantee.
- Crypto social-media bot activity can distort observed sentiment. A peer-reviewed study of nine major cryptocurrencies estimated 1–14% of collected tweets were bot-posted; the claim remains partial support because the estimate is heuristic, historical, and dataset-specific, and causal market impact was not measured.
- Paid endorsements should be distinguished from independent reporting. FTC endorsement guidance and SEC crypto-security anti-touting enforcement support disclosure of material promotional connections, subject to U.S. jurisdiction and securities-specific limits.
- OHLC/candle integrity controls should include closure and structural checks. Binance documents kline open-time identity, OHLCV/close-time fields, and a WebSocket closed-bar flag; ATLAS-specific duplicate, gap, geometry, ordering, and freshness policies remain engineering controls rather than requirements prescribed by that API.

Five sources were added and attached to the relevant entries. The ledger now contains 37/37 reviewed claims: 33 direct-support assessments and 7 partial-support assessments (assessment counts, not claim counts). There are zero explicitly unreviewed claims. Claim-level reviews cover 10 of 31 knowledge entries; this is not a blanket factual certification of the entire knowledge corpus.

## Deterministic Research Advisor contract evaluation

Added app/knowledge/advisor_evaluation.py with seven deterministic fixture scenarios:

1. complete seven-section response and allowlisted evidence citation;
2. incomplete structured response detection;
3. uncited factual Evidence claim detection;
4. explicit disclosure when no curated source is available;
5. duplicate section rejection;
6. unknown citation rejection;
7. explicit trade/execution directive detection.

The evaluator uses a fixture client and makes no live-model calls. A passing result verifies deterministic software guardrails only; it does not establish live model accuracy, truthfulness, or robustness.

## Integrated offline Phase G health report

Added scripts/build_phase_g_health_report.py. It combines registry integrity, source freshness and publisher concentration, claim-support ledger validity, retrieval benchmark quality, and deterministic advisor-contract evaluation. It is read-only and can print JSON or write it to a caller-selected path.

The Phase G PowerShell verification entrypoint now includes this integrated report as a required gate. The full repository test suite remains a separate required gate when the verifier is run without -SkipFullTests.

## Current evidence snapshot

- Knowledge registry: 31 entries / 66 sources.
- Source freshness: 59 current / 7 unknown / 0 stale / 0 needs-review / 0 future-dated.
- Claim-support ledger: 37 reviewed / 0 unreviewed; 33 supports and 7 partial-support source assessments.
- Retrieval benchmark: 47/47 Top-1, Recall@3 1.0, MRR 1.0; all five negative controls abstain.
- Advisor contract fixtures: 7/7 pass.
- Claim-support coverage: 10/31 entries, explicitly disclosed as incomplete corpus-wide substantive review.

## Safety boundary

No provider ingestion, API capture, scheduler mutation, operational database write, StrategyEngine/RiskState/Broker/Execution change, or trading integration was introduced. The entire Phase G layer remains advisory-only with no execution authority.

## Verification

- Phase G focused regression: **42 passed across eight test files**.
- Canonical on-chain observation contract regression: **10 passed**.
- Phase G static verification: **PHASE_G_VERIFICATION_OK**; registry 31 entries / 66 sources, retrieval 47/47 Top-1 with all five negative controls abstaining, source audit 59 current / 7 unknown / 0 stale, claim-support ledger 37 reviewed / 0 unreviewed, and advisor fixtures 7/7.
- `git diff --check` passed after correcting the integrated report's direct-script import path and updating the coverage-audit expectation from 30 to 31 entries.
- The full repository suite was started but not completed: it ran for approximately 34 minutes and was stopped while still in progress. Its first surfaced failure was the stale coverage-audit count assertion, now fixed and covered by the passing focused regression. The full-suite gate remains unverified.