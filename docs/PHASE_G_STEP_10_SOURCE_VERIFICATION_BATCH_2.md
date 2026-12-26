# ATLAS Phase G — Step 10: Source Verification Batch 2

Date: 2026-12-25
Status: Implemented and focused verification passed.

## Objective

Reduce the unverified-source queue using exact page-open checks while preserving the distinction between reachability and substantive evidence support.

## Sources checked

Opened the exact registry URLs for eight additional sources:

- CFTC virtual-currency risk advisory (`cftc_crypto_risk`).
- CFTC pump-and-dump advisory (`cftc_pump_dump`).
- CFTC digital-asset fraud guidance (`cftc_digital_asset_frauds`).
- CME CVOL index methodology explainer (`cme_cvol_index`).
- CME CVOL skew explainer (`cme_cvol_skew`).
- Binance USDⓈ-M futures market-data API documentation (`binance_usdm_api`).
- Bybit V5 ticker market-data documentation (`bybit_v5_market`).
- Gate API v4 futures documentation (`gateio_futures_api`).

## Changes

- Added these eight IDs to the idempotent `scripts/mark_phase_g_sources_verified.py` allowlist.
- Recorded `last_verified_at=2026-12-25`, `verification_status=reachable`, `verification_method=direct_page_open`, and a scope statement limiting the claim to URL reachability and page identity.
- Updated source-audit regression expectations from 21/30 to 29/22 current/unknown.

## Verification

- Source registry remains 30 entries / 51 sources, with no unresolved or unreferenced IDs.
- Source freshness audit: **29 current, 22 unknown, 0 stale, 0 needs-review, 0 invalid-future-date**.
- Focused knowledge/source/research suite: **35 passed**.
- Compileall and `git diff --check`: passed; Git emitted line-ending normalization warnings only.

## Limitations

Page-open checks do not prove that the linked publication supports every statement in its knowledge entry, nor do they certify independence between sources. The remaining 22 unknown sources are not assumed broken.

## Safety decision

**Advisory-only. Execution authority: none.**
