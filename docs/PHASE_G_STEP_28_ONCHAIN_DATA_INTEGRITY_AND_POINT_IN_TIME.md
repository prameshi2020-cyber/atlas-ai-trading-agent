# Phase G / Step 28 — On-chain Data Integrity and Point-in-Time Semantics

Date: 2026-12-26

## Scope

This step strengthens the curated on-chain exchange-flow knowledge entry and its claim-to-source ledger. It is a documentation and evidence-governance change only. No provider API calls, collectors, market feeds, databases, strategy logic, risk state, broker, or execution components are changed.

## Findings supported by inspected provider/protocol documentation

1. **Entity labels are estimates.** Glassnode defines entities as address clusters estimated through proprietary heuristics. Entity-based series are mutable as clustering improves.
2. **Exchange labels are incomplete and revisable.** Glassnode describes verified disclosures, external tags, and clustering as label inputs. It warns that balances may be incomplete/lower bounds, labels can be revised retrospectively, and wallet reshuffling can produce misleading preliminary flows.
3. **PIT is a data contract, not just a suffix.** Glassnode describes PIT data as immutable snapshots of what was known at the time. Its computed_at field is tracked since September 2024, may be omitted for older points, and computation can precede API publication. PIT coverage begins only when tracking for the metric began.
4. **Provider timestamps and quality states matter.** Coin Metrics documents daily network data computed at 00:00 UTC for the preceding 24-hour interval, configurable min_confirmations for block-frequency data, and flash / reviewed / revised statuses for selected metrics.
5. **Confirmation depth is chain-specific.** Bitcoin's developer guide explains that confirmations increase protection against transaction replacement and that the most recent block may be replaced. This is not generalized to other chains.

## ATLAS implications

For any future on-chain observation contract, preserve at minimum:
- provider and exact metric identifier;
- asset and chain;
- observation/event timestamp;
- computation or retrieval timestamp when supplied;
- aggregation interval and timezone;
- provider review/revision state when supplied;
- confirmation depth or provider confirmation policy where relevant;
- current-history versus point-in-time mode;
- PIT coverage start and missingness of computed_at.

A backtest must not silently substitute today's reconstructed exchange labels or entity clusters for historical information. If provider PIT data is unavailable for the required date range, the feature must be marked non-PIT-safe or excluded from point-in-time claims. Large exchange movements remain contextual observations, not proof of selling intent.

## Claim-support ledger

Added five reviewed claims to the claim-support ledger, all attached to the existing on-chain exchange-flow entry. Provider-specific limitations are recorded per assessment. Registry source count increases from 51 to 55; claim ledger count increases from 27 to 32.

## Safety boundary

Advisory-only. No execution authority. No writes to atlas.db or market-feed databases. No changes to StrategyEngine, RiskState, Broker, Execution, collectors, schedulers, or dashboard controls.

## Verification

Focused tests and Phase G static verification are recorded after execution below. Full repository regression is not implied unless explicitly run.


Verification update: focused knowledge/retrieval/advisor/architecture regression passed 66 tests across eight files. The wider nine-file selection exposed one stale assertion in test_daily_trend_advisory_radar_wiring.py: it expected the old .tmp_core3_radar_stage path although the wrapper now uses tmp\\core3_radar_stage. The assertion was aligned to the current wrapper path; this is a test-only correction. Phase G static verification returned PHASE_G_VERIFICATION_OK; registry 30 entries / 55 sources, retrieval 44/44 Top-1, negative controls 5/5 abstained, source audit 48 current / 7 unknown / 0 stale, claim ledger 32 claims / 28 reviewed. Full repository suite was not run.

Final regression after aligning the legacy radar temp-path assertion: **67 passed across nine focused files**. The static verification was rerun and returned **PHASE_G_VERIFICATION_OK**. Full repository regression remains unrun.
