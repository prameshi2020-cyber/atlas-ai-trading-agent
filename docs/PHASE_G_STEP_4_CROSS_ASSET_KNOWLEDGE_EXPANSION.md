# ATLAS Phase G — Step 4: Macro, FX, Equities, Gold, and Cross-Asset Knowledge

Date: 2026-12-25
Status: Implemented; registry, retrieval benchmark, and focused tests passed.

## Objective

Expand the research corpus beyond crypto-native concepts using official statistics, central-bank documentation, regulators, and clearly identified industry methodology. Add bounded explanatory knowledge, not a live data collector or an asset-price prediction system.

## Changes

- Added 13 source records from the Federal Reserve, BLS, BEA, Federal Reserve Bank of St. Louis, BIS, ECB, World Gold Council, SEC, ICI, and CFTC.
- Added 8 knowledge entries:
  1. Macroeconomic indicators and monetary-policy transmission.
  2. Macro data vintages, revisions, and point-in-time integrity.
  3. FX market structure, carry, and reference-rate limitations.
  4. Gold market drivers, demand composition, and fund-flow interpretation.
  5. Equity fundamentals, regulatory filings, and point-in-time disclosure.
  6. ETF net issuance, fund flows, and positioning-data interpretation.
  7. Cross-asset macro transmission and conditional correlation.
  8. News/event provenance, surprise, and attribution methodology.
- Expanded retrieval benchmark from 17 to 25 representative queries.
- Expanded macro coverage target to include macro-data vintage methodology.
- Kept all knowledge records descriptive, scoped, and explicit about their limitations.

## Important methodological guardrails

- Macro releases have different definitions, reference periods, release timestamps, and revision behavior. A current revised series must not be substituted for what was known at the historical decision time.
- FX is decentralized and OTC; BIS aggregate turnover and ECB reference rates are not executable quotes.
- Gold has multiple demand channels. Gold ETF holdings changes and dollar fund flows are distinct measurements.
- SEC XBRL facts require taxonomy, unit, context, dimensions, fiscal period, and filing-time interpretation.
- ETF issuance/redemption, mutual-fund cash flows, secondary-market trading volume, and assets-under-management changes are not interchangeable.
- COT reports are delayed and threshold-based; they do not reveal all participants or intent.
- Cross-asset correlation is conditional and is not a stable hedge guarantee.
- Event-study price moves do not establish causality; anticipation, concurrent news, revisions, liquidity, and selection bias matter.

## Verification

- Registry validation: valid; **26 entries, 43 sources**, no unresolved references, no unreferenced sources, no schema issues.
- Retrieval benchmark: **25/25 top-1**, Recall@3 100%, MRR 1.00.
- Focused knowledge/research suite: **31 passed** after this expansion.
- Coverage audit: **14 covered, 2 partial, 0 gaps** under the configured entry-count rules.
- No live data ingestion, external API calls from ATLAS, or production database writes were introduced.

## Remaining partial targets

- FX: currently one broad methodology entry; needs additional independent material on currency regimes, balance of payments, and forward/derivative mechanics.
- Equities/fundamentals: currently one broad filings entry; needs separate accounting-quality, valuation, and earnings-event research.

Coverage counts are only triage. The registry still needs source freshness, independence, and claim-level support review.

Step 5 subsequently added two deeper FX entries and two deeper equity entries. The latest 30-entry corpus now meets all 16 configured entry-count thresholds; see PHASE_G_STEP_5_FX_EQUITY_RESEARCH_DEPTH.md. This still does not certify source quality.

## Safety decision

**Advisory-only. Execution authority: none.**
