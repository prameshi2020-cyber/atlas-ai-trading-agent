# ATLAS Phase G — Step 11: Source Verification Batch 3

Date: 2026-12-25
Status: Implemented and focused verification passed.

## Objective

Continue reducing the unknown source queue using exact URL checks, without treating inaccessible pages as verified or changing source claims.

## Sources checked

Six additional registry URLs were opened successfully:

- Binance Academy funding-rate explainer (`binance_funding`).
- Binance Futures funding-rate FAQ (`binance_funding_faq`).
- Binance Spot WebSocket Streams documentation on the official Binance GitHub repository (`binance_spot_streams`).
- CoinGlass API overview (`coinglass_derivatives_overview`).
- Glassnode research explainer on exchange metrics and wallet-label limitations (`glassnode_exchange_metrics`).
- OKX V5 API documentation (`okx_public_market`).

Two additional URLs were attempted but were not accessible through the page-opening tool (`binance_api_limits`, `glassnode_point_in_time`); their metadata was deliberately left unchanged and their status remains unknown.

## Changes

- Added the six successfully opened source IDs to the idempotent `scripts/mark_phase_g_sources_verified.py` allowlist.
- Recorded reachability/page-identity metadata with the same scope limitation used in prior batches.
- Updated source-audit regression expectations to 35 current and 16 unknown.

## Verification

- Source registry: 30 entries / 51 sources; no unresolved or unreferenced IDs.
- Source freshness audit: **35 current, 16 unknown, 0 stale, 0 needs-review, 0 invalid-future-date**.
- Focused knowledge/source/research suite after Steps 10–12: **35 passed**.
- Compileall and `git diff --check`: passed; Git emitted line-ending normalization warnings only.

## Limitations

Page-open checks do not prove claim-level support, freshness of all content on a site, or independence of publishers. Two inaccessible pages remain unknown; no inference is made that they are broken.

## Safety decision

**Advisory-only. Execution authority: none.**
