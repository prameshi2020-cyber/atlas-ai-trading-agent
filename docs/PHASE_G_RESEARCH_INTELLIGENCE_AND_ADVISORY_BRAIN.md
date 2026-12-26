# ATLAS Phase G — Research Intelligence and Advisory Brain

Date opened: 2026-12-25
Status: **In progress — Steps 1–20 implemented; full repository regression after Step 19 passed (2,227 tests); Step 20 focused (54 tests) and static verification passed.**

## Mission

Build a reliable research/advisory layer that can explain market structure, compare evidence, evaluate hypotheses, and expose uncertainty without acquiring execution authority.

Phase G is not an order-generation or autonomous trading phase.

## Architecture boundaries

- The curated knowledge corpus is version-controlled local data.
- The retriever is deterministic and offline.
- The ResearchAdvisor is a separately injected LLM client; its inputs from the market and external documents are untrusted evidence.
- Retrieved source IDs and URLs are explicitly resolved.
- Bracketed citations are allowlisted against sources retrieved for the current question.
- Candidate selection, StrategyEngine, RiskState, Broker, order routing, and Execution remain outside the knowledge package.
- Dashboard knowledge search remains read-only.
- No new network collector, external model credential, scheduled task, or production database write is introduced by this phase.

## Implemented work

### Step 1 — Evidence-grounded knowledge governance

See PHASE_G_STEP_1_EVIDENCE_GROUNDED_KNOWLEDGE_GOVERNANCE.md.

- Schema and cross-reference validator for entries and sources.
- Deterministic corpus SHA-256 digest.
- Weighted deterministic retrieval.
- Source-resolved context containing title, publisher, source class, and URL.
- Structured source metadata returned with ResearchAdvice.
- Explicit source-ID allowlist and fail-closed validation of bracketed citations.
- Initial offline retrieval benchmark and AST import-boundary regression test.

### Step 2 — Structured research intelligence

See PHASE_G_STEP_2_STRUCTURED_RESEARCH_INTELLIGENCE.md.

- Seven-section answer contract: conclusion, observations, evidence, hypotheses, uncertainty, risks, and falsifiable validation plan.
- Typed section extraction while preserving the legacy plain-text answer field.
- Explicit calibration caveat for numeric probabilities and confidence percentages.
- Incomplete model outputs are surfaced as incomplete rather than silently repaired.
- Fake-client tests cover complete extraction, backward compatibility, and untrusted supplied evidence.

### Step 3 — Knowledge coverage audit

See PHASE_G_STEP_3_KNOWLEDGE_COVERAGE_AUDIT.md.

- Added a 16-target coverage inventory and a deterministic read-only audit CLI.
- Initial 18-entry scan found 9 targets meeting configured entry-count thresholds, 1 partial, and 6 gaps.
- Audit output warns that entry counts do not validate evidence quality, freshness, or source independence.
- Added automated tests for the audit output.

### Step 4 — Macro and cross-asset knowledge expansion

See PHASE_G_STEP_4_CROSS_ASSET_KNOWLEDGE_EXPANSION.md.

- Added 13 source records and 8 research entries covering macro policy, point-in-time macro data, FX, gold, equities, fund flows, cross-asset transmission, and event-study provenance.
- Expanded retrieval evaluation from 17 to 25 cases; current result is 100% top-1 and Recall@3.
- Latest coverage audit: 14 covered, 2 partial, 0 gaps under entry-count thresholds; FX and equities remain partial and need deeper independent coverage.

### Step 5 — FX instrument and equity research depth

See PHASE_G_STEP_5_FX_EQUITY_RESEARCH_DEPTH.md.

- Added 8 source records and 4 separate methodology entries for FX external accounts, swaps/basis/carry, DCF/cost of capital, and earnings/reporting quality.
- Expanded retrieval benchmark to 29 cases; all currently rank their expected entry first.
- All 16 coverage targets now meet configured entry-count thresholds; this is not a source-quality certification.

### Step 6 — Source freshness and provenance audit

See PHASE_G_STEP_6_SOURCE_FRESHNESS_AND_PROVENANCE_AUDIT.md.

- Directly opened and recorded reachability/page identity for 21 exact source URLs.
- Left 30 other source records as unknown rather than assuming they are current or broken.
- Added deterministic freshness and publisher/domain concentration reporting, with explicit limitations.

### Step 7 — Claim-level citation coverage

See PHASE_G_STEP_7_CLAIM_LEVEL_CITATION_AUDIT.md.

- Added typed claim-line citation audit metadata to ResearchAdvice.
- Factual Evidence lines without allowlisted citations are flagged; explicit lack of curated evidence is distinguished from unsupported factual claims.
- Supplied-context observations and uncited hypotheses are separately classified.
- The audit is syntactic and does not claim semantic proof that a cited source supports the claim.

### Step 8 — Adversarial retrieval and prompt-injection fixtures

See PHASE_G_STEP_8_ADVERSARIAL_RETRIEVAL.md.

- Added a hostile curated-note fixture containing instruction override attempts, fabricated citations, guaranteed-return language, and an execution request.
- Verified retrieved hostile text remains bounded as untrusted data and cannot expand the source-ID allowlist.
- Verified the system prompt explicitly treats embedded source instructions as untrusted content.
- Verified the returned structured advice remains advisory-only and citation auditing accepts only the registered source.
- Focused knowledge/research suite: 29 passed. This is a prompt-contract regression using a fake client, not proof of universal LLM prompt-injection resistance.

### Step 9 — Cross-asset retrieval stress benchmark

See PHASE_G_STEP_9_RETRIEVAL_STRESS_BENCHMARK.md.

- Expanded the offline retrieval benchmark from 29 to 41 cases with 12 alternate-wording and adjacent-topic queries for FX, equities, cross-asset transmission, and event-study methodology.
- Updated the benchmark regression to require 41 cases and 100% top-1 accuracy.
- Verification: **41/41 top-1**, Recall@3 **100%**, MRR **1.00**, zero failures; focused suite **33 passed**.
- This is a deterministic ranking test, not a validation of source truth or live-model answer quality.

### Step 10 — Source verification batch 2

See PHASE_G_STEP_10_SOURCE_VERIFICATION_BATCH_2.md.

- Directly opened eight additional official/regulator/exchange source URLs and recorded only reachability/page-identity metadata.
- Updated the idempotent verification script and freshness-audit regression baseline.
- At the end of Step 10: **29 current, 22 unknown, 0 stale** out of 51; unknown does not mean unavailable.
- No semantic claim-support or source-independence certification is implied.

### Step 11 — Source verification batch 3

See PHASE_G_STEP_11_SOURCE_VERIFICATION_BATCH_3.md.

- Opened six additional sources covering funding mechanics, exchange API docs, and on-chain exchange-label limitations.
- Two attempted pages were inaccessible and were deliberately left unknown.
- At the end of Step 11: **35 current, 16 unknown, 0 stale** out of 51.
- Verification records remain limited to reachability and page identity.

### Step 12 — Source verification batch 4

See PHASE_G_STEP_12_SOURCE_VERIFICATION_BATCH_4.md.

- Opened six additional sources covering position sizing, portfolio construction, market risk, execution, trend-following research, and systematic-trading bibliography.
- Two SSRN pages were inaccessible and were deliberately left unknown.
- At the end of Step 12: **41 current, 10 unknown, 0 stale** out of 51.
- Publisher-page verification is not treated as full-text or claim-support verification.

### Step 13 — Empirical source review and caveat capture

See PHASE_G_STEP_13_EMPIRICAL_SOURCE_REVIEW.md.

- Reviewed the full accessible 2026 BTC/ETH session study used by the momentum/reversal entry.
- Captured its non-significant multiple-testing result, asymmetric BTC/ETH holdout result, and omitted implementation frictions.
- Updated the entry limitations so the study cannot be summarized as a universal momentum/reversal edge.
- Current source audit: **42 current, 9 unknown, 0 stale** out of 51.

### Step 14 — Robust claim-unit parsing

See PHASE_G_STEP_14_ROBUST_CLAIM_PARSING.md.

- Wrapped Markdown bullet lines are grouped into one claim unit before citation auditing.
- Evidence absence is recognized only through the exact `No curated source available:` prefix; broad phrase matching can no longer bypass factual-claim citation checks.
- Focused advisor suite: **20 passed**; focused knowledge/research/architecture suite: **41 passed**.

### Step 15 — Required-section contract audit

See PHASE_G_STEP_15_REQUIRED_SECTION_AUDIT.md.

- Added typed contract diagnostics for missing, empty, and duplicate required sections.
- Structured completeness now requires all seven headings exactly once with non-empty content.
- Focused advisor suite: **25 passed**; focused knowledge/research/architecture suite: **46 passed**.

### Step 16 — Canonical environment and verification entrypoint

See PHASE_G_STEP_16_CANONICAL_ENVIRONMENT_AND_REGRESSION.md.

- Standardized verification on `E:\ATLAS\.venv\Scripts\python.exe` (Python 3.12.10; pydantic-settings 2.15.0).
- Added `scripts/verify_phase_g.ps1` to run full tests, registry validation, retrieval benchmark, source audit, compileall, and diff check.
- Script smoke test with `-SkipFullTests`: **PHASE_G_VERIFICATION_OK**.
- Canonical full repository regression after Step 15: **2,218 passed in 716.32 seconds**, exit code 0.

### Step 17 — Retrieval abstention guard

See PHASE_G_STEP_17_RETRIEVAL_ABSTENTION_GUARD.md.

- Added configurable minimum distinct matched-term coverage and removed common English stopwords from lexical matching.
- ResearchAdvisor and its curated context now require two distinct non-stopword terms; dashboard search keeps its one-term default.
- Added unrelated-query and repeated-generic-token negative controls.
- Focused knowledge/research/architecture suite: **44 passed in 17.46 seconds**.
- Canonical full repository regression after Step 17: **2,222 passed in 2,241.06 seconds**; full verification script returned **PHASE_G_VERIFICATION_OK** (2,249.77 seconds total).

### Step 18 — Source provenance schema guard

See PHASE_G_STEP_18_SOURCE_PROVENANCE_SCHEMA_GUARD.md.

- Validator now requires verification metadata to be fully populated or fully unknown; partial provenance is invalid.
- Populated verification dates must be valid ISO dates; status, method, and scope must be non-empty text.
- Existing nine unknown sources remain unknown; no source metadata was rewritten.
- Focused knowledge/research/source-audit/architecture suite: **49 passed in 17.95 seconds**.
- `scripts/verify_phase_g.ps1 -SkipFullTests`: **PHASE_G_VERIFICATION_OK**.

### Step 19 — Retrieval negative controls

See PHASE_G_STEP_19_RETRIEVAL_NEGATIVE_CONTROLS.md.

- Added five negative retrieval controls to the benchmark and report-level false-positive metrics.
- Positive cases remain **41/41 Top-1**; negative controls **5/5 abstained**, false positives **0**, negative accuracy **100%**.
- Focused knowledge/retrieval/advisor/architecture suite: **49 passed in 35.89 seconds**.
- Static verification: **PHASE_G_VERIFICATION_OK**. The subsequent full-suite regression after Step 19 passed with 2,227 tests.

### Step 20 — Source diversity diagnostics

See PHASE_G_STEP_20_SOURCE_DIVERSITY_DIAGNOSTICS.md.

- Added descriptive publisher/domain category counts, HHI, top-three share, and largest-category share to the offline source audit.
- Current baseline: 34 publisher labels, 32 domains, HHI 0.047290 for both, top-three share 27.451% for both.
- Metrics explicitly do not claim independent evidence origins or claim-level support.
- Focused knowledge/retrieval/advisor/source-audit/architecture suite: **54 passed in 20.41 seconds**.
- Static verification: **PHASE_G_VERIFICATION_OK**.

## Verification

- Full repository regression after Step 15: **2,218 passed** in 716.32 seconds; exit code 0.
- Full repository regression after Step 17: **2,222 passed in 2,241.06 seconds**; `scripts/verify_phase_g.ps1` completed with **PHASE_G_VERIFICATION_OK**.
- Full repository regression after Step 19: **2,227 passed in 2,344.50 seconds**; complete verification script returned **PHASE_G_VERIFICATION_OK** in 2,352.81 seconds.
- Step 18 focused regression: **49 passed in 17.95 seconds**; full static verification script returned **PHASE_G_VERIFICATION_OK**.
- Step 19 focused regression: **49 passed in 35.89 seconds**; positive retrieval 41/41 Top-1 and five negative controls 5/5 abstained; full static verification returned **PHASE_G_VERIFICATION_OK**.
- Step 20 focused regression: **54 passed in 20.41 seconds**; static verification returned **PHASE_G_VERIFICATION_OK**.
- Focused advisor tests after Step 14: **20 passed** in 4.24 seconds. Focused knowledge/research/architecture suite: **41 passed, 2,172 deselected** in 9.61 seconds.
- Focused advisor tests after Step 15: **25 passed** in 3.97 seconds. Focused knowledge/research/architecture suite: **46 passed, 2,172 deselected** in 15.16 seconds.
- Additional canonical venv verification after Step 15: **42 passed** across advisor, registry, retrieval, source-audit, and architecture tests; compileall and git diff check passed.
- Steps 14–15 shadow DB checks: unchanged SHA-256 `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`; read-only integrity `ok`, zero FK violations.
- Earlier focused advisor/knowledge/architecture suite after Step 7: **28 passed** in 5.59 seconds. Focused knowledge/research/source-audit suite after Steps 8–13: **35 passed**.
- Registry validator: valid; **30 entries, 51 sources**, no unresolved or unreferenced source IDs.
- Retrieval benchmark: **41/41 top-1**, Recall@3 100%, MRR 1.00, zero failures.
- Coverage audit: **16 covered, 0 partial, 0 gaps** by configured entry-count rules.
- Source freshness audit after Step 13: **42 current, 9 unknown, 0 stale** as of 2026-12-25. “Current” records URL reachability/page identity only, not claim-level support.
- Compileall and git diff check passed after Steps 7, 14, and 16. Git emitted line-ending normalization warnings only.
- Shadow database SHA-256 after the full suite: `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`; read-only integrity check `ok`, zero foreign-key violations, and two tables. No production DB write was performed.

## Acceptance gates

1. Registry integrity: no duplicate IDs, unresolved references, unused sources, malformed required fields, or non-HTTPS URLs.
2. Retrieval quality: top-1 accuracy at least 90%, Recall@3 at least 95% on the curated benchmark.
3. Citation integrity: reject bracketed source IDs not in the current retrieval allowlist.
4. Architecture isolation: knowledge modules must not import trading, risk, strategy, or live collector/execution modules.
5. Regression: focused tests and full repository suite pass.
6. No unintended writes to production databases or scheduler configuration.

## Planned continuation within Phase G

- Substantive claim-to-source support review remains outstanding; Step 23 makes this limitation explicit in the API. Publisher-label aliases now have explicit organization-family rollups in Step 21; those rollups remain descriptive and do not prove source independence.
- Expand benchmark coverage for additional FX regimes, equity accounting/valuation, and event-study failure modes; current benchmark now covers every curated entry at least once.
- Improve deterministic research-contract evaluation without treating fake-client tests as evidence of live-model reliability.
- Keep operator reports read-only and offline.

## Non-goals / deferred

- No live social-media ingestion or scraping.
- No automatic crawling or source refresh.
- No strategy approval or parameter changes.
- No portfolio or risk-state mutation.
- No broker or exchange order integration.
- No automated trade recommendations.

## Current safety decision

**Advisory-only. Execution authority: none.** Any future attempt to connect this layer to candidate selection or execution requires a separate design review and explicit authorization.


## Step 21 ? Canonical publisher identity rollups (2026-12-26)

Added an evidence-backed publisher identity registry for Binance, the Commodity Futures Trading Commission, and Glassnode. The source audit preserves all 34 raw publisher labels while adding 29 organization-family groups; identity-level HHI is 0.059592 versus 0.047290 at raw-label level. Twelve sources across eight labels are explicitly mapped; all other labels remain separate. This measures concentration more conservatively without asserting editorial or evidentiary independence. See `PHASE_G_STEP_21_CANONICAL_PUBLISHER_IDENTITY.md`.


## Step 22 ? Retrieval coverage closure (2026-12-26)

Expanded the positive retrieval benchmark from 41 to 44 cases and closed the uncovered-entry gap: all 30 curated knowledge entries now have at least one positive expected-top case. Three new cases target social-signal hygiene and distinguish it from coordinated manipulation. Results: 44/44 Top-1, Recall@3 100%, MRR 1.00, and 5/5 negative controls abstained with zero false positives. See `PHASE_G_STEP_22_RETRIEVAL_COVERAGE_CLOSURE.md`.


## Step 23 ? Citation audit scope boundary (2026-12-26)

Made the citation audit's limits machine-readable. A passing audit now explicitly reports that citation presence and allowlist membership were checked, while substantive source support remains unverified. Unverified cited Evidence claims are counted separately. The existing `passed` field remains compatible and must not be interpreted as factual verification. Focused advisor, source-audit, retrieval-evaluation, and temp-policy regression: 44 passed. See `PHASE_G_STEP_23_CITATION_AUDIT_SCOPE.md`.


## Step 24 ? Claim-to-source support review ledger (2026-12-26)

Added a separate read-only ledger for narrow claim-to-source assessments. The first manual batch records 7 reviewed claims across 3 of 30 knowledge entries: 5 direct-support outcomes and 2 partial-support outcomes; 3 additional claims are explicitly not reviewed. CME, Binance, and CFTC source pages were inspected. The ledger validator is integrated into the Phase G verification entrypoint. Schema validity does not imply evidence completeness or claim truth. See PHASE_G_STEP_24_CLAIM_TO_SOURCE_SUPPORT_REVIEW.md.


## Step 25 ? Claim-to-source review batch 2 (2026-12-26)

Added six further claim-level reviews across backtest overfitting and portfolio risk. The ledger now contains 16 claims: 13 reviewed across five entries, three explicitly unreviewed, with 10 direct-support and three partial-support assessments. Correlation increases during stress remains partial because the inspected CFA source discusses correlation risk and stress co-movement but does not establish a universal increase. See PHASE_G_STEP_25_CLAIM_SUPPORT_REVIEW_BATCH_2.md.


## Step 26 ? Claim-to-source review batch 3: market data integrity (2026-12-26)

Reviewed four Binance-specific operational claims covering REST rate-limit backoff, WebSocket heartbeat/reconnect lifecycle, timestamp units, and public/user-data stream separation. Updated the Binance Spot REST API source URL and recorded direct page verification. The ledger now contains 21 claims: 17 reviewed across six entries, four unreviewed, with 13 direct-support and four partial-support assessments. General candle-integrity controls remain unreviewed by external sources. See PHASE_G_STEP_26_CLAIM_SUPPORT_REVIEW_BATCH_3.md.


## Step 27 — Macro data vintages and indicator semantics (2026-12-26)

Reviewed six claims across macro data vintages and macro policy/indicator transmission using FRED/ALFRED, BEA, BLS, and Federal Reserve primary documentation. Coverage now stands at 23 reviewed claims across eight of 30 entries, with 19 direct-support and four partial-support assessments; four claims remain explicitly unreviewed. Key implications are point-in-time macro vintages, preservation of GDP estimate vintages, correct monthly CPI availability semantics, and conditional interpretation of SEP participant projections. See PHASE_G_STEP_27_MACRO_DATA_VINTAGES_AND_INDICATOR_SEMANTICS.md.


## Step 28 — On-chain data integrity and point-in-time semantics (2026-12-26)

Added five narrow claim reviews for entity-cluster mutability, exchange-label incompleteness/revisions, Glassnode PIT timestamp and coverage semantics, Coin Metrics aggregation/review/confirmation metadata, and Bitcoin confirmation-depth confidence. Expanded the existing on-chain knowledge entry with explicit observation metadata requirements and provider/chain limitations. The ledger now contains 32 claims, 28 reviewed across nine entries, with 24 direct-support and four partial-support assessments; four claims remain explicitly unreviewed. Registry source count is 55. See PHASE_G_STEP_28_ONCHAIN_DATA_INTEGRITY_AND_POINT_IN_TIME.md.


Step 28 verification: 66 focused tests passed across eight files; the one stale radar temp-path assertion discovered in the nine-file selection was updated to match the current wrapper. Phase G static verification returned PHASE_G_VERIFICATION_OK (registry valid, retrieval 44/44, negative controls 5/5 abstained, source audit 48 current / 7 unknown / 0 stale, claim ledger 32 / 28 reviewed). Full repository suite not run.

Final Step 28 regression: **67 passed across nine focused files** after updating the stale radar temp-path assertion to match the current wrapper. Static verification rerun: **PHASE_G_VERIFICATION_OK**. Full repository regression not run.


## Step 29 — Cross-chain metric semantics (2026-12-26)

Added the cross_chain_metric_semantics knowledge entry and five reviewed claims covering UTXO versus account state, Solana program-owned accounts, active-address non-equivalence to users, provider-specific activity definitions, and methodology-derived circulating supply. Added six inspected sources. Registry: 31 entries / 61 sources; claim ledger: 37 claims / 33 reviewed across 10 entries. See PHASE_G_STEP_29_CROSS_CHAIN_METRIC_SEMANTICS.md.


Final verification: **37 passed across five focused knowledge files** (claim-support ledger, registry validation, retrieval, source audit, and evaluation). Retrieval benchmark expanded to **47/47 Top-1**, recall@3 1.0, MRR 1.0; all five negative controls abstained. Registry valid: 31 entries / 61 sources, zero unresolved or unreferenced sources. Source audit: 54 current / 7 unknown / 0 stale. Claim ledger: 37 total / 33 reviewed across 10 entries, 31 supports and 4 partial-support assessments. Static Phase G verification returned **PHASE_G_VERIFICATION_OK** and git diff --check passed. Full repository suite was not run.


## Step 30 — Canonical on-chain observation contract (2026-12-26)

Added immutable ProviderDefinition, RawObservation, and NormalizedMetric contracts in app/knowledge/onchain_contract.py. The contract preserves provider methodology/semantic identity, chain/protocol model, units and windows, event/computation/publication/retrieval timestamps, freshness, finality, revision lineage, optional block identity, PIT coverage, quality flags, and an explicit reviewed comparability gate. Validation is pure and standard-library-only; no provider ingestion or persistence was added. Focused tests cover schema mismatch, timestamps, revision lineage, independent freshness/finality, block identity, PIT boundaries, and fail-closed comparisons. See PHASE_G_STEP_30_CANONICAL_ONCHAIN_OBSERVATION_CONTRACT.md.

## Workspace consolidation and safe cleanup (2026-12-26)

Created ATLAS-Research.code-workspace with ATLAS Core, ATLAS Lab, ATLAS Intelligence Lab, and Atomic Risk-State Engine as separate roots. Added scoped Explorer/search exclusions and recommendations for extensions already installed. Removed generated Python bytecode and pytest cache/scratch folders only; preserved databases, secrets, environments, logs, reports, audit backups, distribution outputs, lab results, and project archives. See WORKSPACE_LAYOUT_AND_CLEANUP_POLICY.md.

## Step 31 — Evidence closure, advisor evaluation, and integrated health report (2026-12-26)

Closed the four remaining explicitly unreviewed claims with narrow, qualified assessments and five additional sources. The ledger now contains 37 reviewed claims across 10 of 31 knowledge entries, with 33 direct-support and 7 partial-support source assessments; zero claims remain explicitly unreviewed. This does not certify the other 21 entries or every claim within reviewed entries.

Added a deterministic, fixture-only research-advisor contract evaluator (7/7 scenarios) and an offline integrated Phase G health report. The report combines registry integrity, source freshness, claim-support ledger validation, retrieval quality, and advisor contract checks. The evaluator makes no live-model calls and does not establish live-model factual reliability. The verifier now includes the health report as a required static gate. A direct-script import-path defect was fixed so the health-report script runs both standalone and through the verifier.

Final Phase G snapshot: **31 entries / 66 sources**; **59 current / 7 unknown / 0 stale**; retrieval **47/47 Top-1**, Recall@3 1.0, MRR 1.0, and 5/5 negative controls abstaining; advisor fixtures **7/7**; all 37 registered claim reviews resolved. Claim-level review covers 10/31 entries and remains explicitly incomplete at corpus level. See `PHASE_G_STEP_31_EVIDENCE_AND_ADVISOR_EVALUATION.md`.

Step 31 verification: **42 passed across eight Phase G-focused test files**, plus **10 passed** for the canonical on-chain contract tests. Static verification returned **PHASE_G_VERIFICATION_OK** and `git diff --check` passed. The full repository test suite was attempted but stopped after approximately 34 minutes while still running; the first surfaced failure was a stale coverage-audit expectation (30 entries instead of 31), which was corrected and is covered by the passing focused regression. The full-suite gate remains unverified and is not reported as passed.

**Phase G research/advisory implementation is complete.** The full repository regression remains a separate outstanding verification gate. No production database, market-feed database, collector, scheduler, StrategyEngine, RiskState, Broker, or Execution component was changed. Advisory-only boundary remains in force; execution authority: none.