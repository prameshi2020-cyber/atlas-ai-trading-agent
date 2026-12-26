# ATLAS Phase G — Step 12: Source Verification Batch 4

Date: 2026-12-25
Status: Implemented and focused verification passed.

## Objective

Verify additional foundational risk, portfolio, execution, trend-following, and systematic-trading references by opening their exact registry URLs.

## Sources checked

Six additional pages opened successfully:

- CME Group position-sizing education (`cme_position_size`).
- CFA Institute active-equity portfolio-construction reading (`cfa_portfolio`).
- CFA Institute market-risk measurement reading (`cfa_risk_measurement`).
- CFA Institute trade-strategy and execution reading (`cfa_trade_execution`).
- AQR's *A Century of Evidence on Trend-Following Investing* (`aqr_century_trend`).
- Pan Macmillan publisher page for Robert Carver's *Systematic Trading* (`carver_systematic_trading`).

Two SSRN pages were attempted but were not accessible through the page-opening tool; both remain unknown and were not marked verified.

## Changes

- Added six source IDs to the idempotent `scripts/mark_phase_g_sources_verified.py` allowlist.
- Recorded page reachability and page-identity metadata only.
- Updated source-audit regression expectations to 41 current and 10 unknown.

## Verification

- Source registry remains 30 entries / 51 sources.
- Source freshness audit: **41 current, 10 unknown, 0 stale, 0 needs-review, 0 invalid-future-date**.
- Focused knowledge/source/research suite after Steps 10–12: **35 passed**.
- Compileall and `git diff --check`: passed; Git emitted line-ending normalization warnings only.

## Limitations

The page checks do not prove semantic support for every knowledge-entry claim. The two inaccessible SSRN records remain unknown, not broken. Publisher pages confirm bibliographic identity, not the contents or quality of the full book/paper.

## Safety decision

**Advisory-only. Execution authority: none.**
