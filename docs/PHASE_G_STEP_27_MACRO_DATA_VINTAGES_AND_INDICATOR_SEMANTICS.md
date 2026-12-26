# ATLAS Phase G — Step 27: Macro Data Vintages and Indicator Semantics

Date: 2026-12-26
Status: Implemented; six claims reviewed against official statistical and central-bank documentation.

## Objective

Reduce look-ahead and interpretation errors in macro research by explicitly separating the information vintage available at a historical decision time from later revisions, and by recording the semantics of major macro indicators.

## Sources inspected

- Federal Reserve Bank of St. Louis: FRED real-time periods and ALFRED historical data retrieval.
- U.S. Bureau of Economic Analysis: GDP release definitions, estimate sequence, and statistical conventions.
- U.S. Bureau of Labor Statistics: CPI Handbook concepts.
- Board of Governors of the Federal Reserve System: Guide to the Summary of Economic Projections.

Source-registry verification metadata was updated only for the exact official pages inspected. The metadata describes page identity and the inspected scope; it is not a blanket certification of every claim.

## Claim review results

Six claims were added to the claim-to-source ledger:

1. Historical macro backtests should use the vintage available at the simulated decision date, not today's revised series — directly supported by FRED/ALFRED real-time retrieval documentation.
2. BEA quarterly GDP advance, second, and third estimates are distinct vintages released as source data become more complete — directly supported.
3. The BEA advance GDP estimate is provisional because source data may be incomplete or revised — directly supported.
4. CPI observations refer to a monthly collection/reference period, not a single timestamp — directly supported by the BLS Handbook.
5. CPI is a consumer price-change index that only approximates a cost-of-living index — directly supported.
6. SEP values are individual participant projections conditional on their own assumptions about appropriate monetary policy, not one unconditional committee forecast — directly supported.

## Engineering implications for ATLAS

- A historical macro feature must carry observation period, release/publication timestamp, retrieval timestamp, and vintage/as-of identifier where the provider exposes it.
- Backtests must select only releases available before the simulated decision timestamp. If the provider cannot supply a historical vintage, the feature must be marked non-point-in-time-safe rather than silently treated as historical truth.
- GDP estimate sequence should remain explicit (advance/second/third or provider equivalent); overwriting earlier vintages destroys auditability.
- Monthly CPI should be aligned to its publication/availability time, not backdated to the first or last day of the observation month as though the value were known then.
- SEP participant distributions should be represented as conditional policy-maker projections, not as realized probabilities or guaranteed policy paths.

These are design implications from the reviewed source semantics. No production data pipeline was changed in this step.

## Current ledger snapshot

- Total claim records: 27.
- Reviewed claims: 23 across 8 of 30 entries.
- Explicitly unreviewed claims: 4.
- Assessment outcomes: 19 supports, 4 partial_support, 0 does_not_support, 0 contradicts.
- Entry coverage: 8/30 (26.7%).

## Verification and safety

The first extended regression run surfaced a stale source-audit fixture pinned to 2026-12-25. Because four source records were legitimately verified on 2026-12-26, the fixture incorrectly classified those records as future-dated when evaluated one day earlier. The fixture's as-of date and expected current/unknown counts were advanced to 2026-12-26; this preserves the production audit's future-date guard rather than weakening it.

Focused claim-support and knowledge registry tests: 14 passed in 22.82s. The expanded knowledge/research regression across architecture boundaries, retrieval, advisor, source audit, validation, and claim support: 64 passed in 120.08s. The full Phase G static verification (-SkipFullTests) returned PHASE_G_VERIFICATION_OK; registry validation reported 30 entries and 51 sources, retrieval benchmark 44/44 Top-1 with 5/5 negative controls abstaining, source audit 43 current / 8 unknown / 0 stale, claim-support ledger valid (27 claims, 23 reviewed), compileall and git diff check passed. The full repository suite was not run. No production database, collector, macro feed, scheduler, StrategyEngine, RiskState, Broker, or execution path was modified.

**Advisory-only. Execution authority: none.**
