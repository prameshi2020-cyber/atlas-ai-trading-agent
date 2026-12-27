# Phase H Offline Integration Runner

## Purpose

`app.analysis.phase_h_integration` is the deterministic orchestration layer for the six Phase H components. It consumes an explicit JSON manifest, calls the existing H1–H5 APIs, and passes their serialized outputs to the H6 unified report builder. `scripts/run_phase_h_integration.py` is the CLI entry point.

The runner does not create missing evidence, infer source timestamps, generate claims, estimate missing returns, or convert an absent component into a pass.

## Input manifest

The manifest is UTF-8 JSON with `schema_version: 1` and exactly these top-level sections:

| Section | Required inputs | Optional inputs |
|---|---|---|
| `evidence` | `dataset`, `design`, `outcome` records matching the H1 dataclasses | None |
| `comparability` | `conventions` array and optional `target_currency` | `price_history` by symbol, `minimum_aligned_returns` |
| `event_alignment` | `events` and `cutoffs` arrays | None |
| `uncertainty` | Object; may be empty | `returns`, `bootstrap`, `trials`, `benchmark_sharpe`, `sample_unit`, `max_lag`, `p_values`, `p_value_method`, `returns_by_period`, `max_splits` |
| `advisor_bridge` | `claims` array | Caller-supplied `uncertainty` metadata |

All timestamps must be ISO-8601 with an explicit UTC offset. Dataclass field names and types are validated; unknown fields fail closed. For FX-converted price history, supply a positive scalar `fx_rate_to_target` or a timestamp-aligned rate array plus `fx_timestamps`. No forward-fill is performed.

The claim-support bridge reads the current, validated registries from `knowledge/claim_support_reviews.json`, `knowledge/entries.json`, and `knowledge/sources.json`. Claims are not generated from the registry; the manifest must provide the exact claim text and optional review/source identifiers.

## Build a manifest from archived local market data

The repository includes app.analysis.phase_h_manifest_builder and the CLI scripts/build_phase_h_manifest.py. It reads only the selected *_1h.csv files in data/research_ohlcv_ext; it does not query SQLite, the network, an exchange, or any broker.

Run these commands from E:\ATLAS:

    .venv\Scripts\python.exe scripts\build_phase_h_manifest.py
    .venv\Scripts\python.exe scripts\run_phase_h_integration.py

The default builder uses BTCUSDT, ETHUSDT, SOLUSDT, and PAXGUSDT. It computes SHA-256 fingerprints, row counts, UTC ranges, timestamp ordering, missing-value ratios, interval gaps, exact cross-asset alignment inputs, and descriptive BTC holdout returns. It explicitly sets point_in_time_verified=false, source_verification=unknown, preregistered=false, walk_forward_windows=0, and holdout_untouched=false. Those are deliberate disclosures, not defaults to be flipped to obtain a passing gate.

The generated BTC holdout is a simple buy-and-hold descriptive benchmark, with a stated approximate round-trip cost assumption. It is not a strategy backtest and its asset-return bootstrap is not a strategy-return confidence interval. The manifest is regenerated from the files on each run; the JSON is an input artifact, not a source of truth independent of those CSVs.

### Current archived-data integration result

The initial local run produced BLOCKED overall, as expected:
- H1 BLOCKED: the CSV does not preserve immutable data vintages/system-availability times; no two-or-more-fold walk-forward result is attached; and the holdout is not untouched.
- H2 REVIEW_REQUIRED: four instruments aligned on 8,760 exact hourly UTC timestamps (8,759 return rows), with no dropped observations or detected interval gaps. Different canonical units mean returns can be compared, not absolute price levels.
- H3 NOT_RUN: no point-in-time event/revision ledger or market-decision cutoffs are present in these CSVs.
- H4 DIAGNOSTICS_PRESENT_NOT_A_GATE: a moving-block bootstrap and effective-sample diagnostic were computed from BTC asset returns in the chronological holdout. These are descriptive asset-return diagnostics, not evidence of predictive strategy edge.
- H5 BLOCKED: no claim is promoted while the H1 research-quality gate is blocked.

The dashboard reader reports the generated artifact as available and fresh while preserving the report's BLOCKED status. This is the intended safe state; do not override the gate without supplying verifiable source vintages and a properly documented study protocol.

## Run

```powershell
E:\ATLAS\.venv\Scripts\python.exe scripts\run_phase_h_integration.py --input reports\research\phase_h_input_latest.json --output reports\research\phase_h_unified_latest.json
```

The runner writes one JSON artifact atomically. The default output is `reports/research/phase_h_unified_latest.json`. It never reads or writes `atlas.db` or `market_feed.sqlite`.

## Component semantics

- H1: preserves `READY_FOR_HUMAN_REVIEW`, `BLOCKED`, `INSUFFICIENT_EVIDENCE`, and `REVIEW_REQUIRED`. The bridge receives `PASS` only for `READY_FOR_HUMAN_REVIEW`; insufficient or review-required evidence maps to `REVIEW_REQUIRED`, and blocked evidence maps to `BLOCKED`.
- H2: convention status is preserved; exact normalized-price alignment runs only when full price history is supplied and conventions permit it.
- H3: timeline validation and as-of alignment run only when both events and cutoffs are supplied. Revision links must form a non-forking chain: a parent revision cannot have multiple distinct successors. Otherwise status is `NOT_RUN`.
- H4: each supplied diagnostic is computed from its raw inputs. Missing inputs remain absent; uncertainty is diagnostic and never a pass/fail gate.
- H5: uses exact review IDs, exact claim text, and the repository's reviewed source assessments. Caller-supplied uncertainty metadata is preserved without recomputation.
- H6: every component must explicitly declare `advisory_only: true` and `execution_authority: "none"`; missing or conflicting markers fail closed. A blocked component blocks the unified report; otherwise it remains `REVIEW_REQUIRED`. There is no composite score and `deployment_ready` is always false.

## Dashboard

The read-only dashboard exposes `GET /api/phase-h-report` and a Phase H card. It reads the generated JSON artifact only; it does not run research from a web request. Missing artifacts are shown as `NOT_AVAILABLE`. Report status and freshness status are separate so a stale report cannot overwrite a component's actual status.

## Validation

Focused tests cover the orchestration path, blocked H1 propagation, H2 price alignment, H3 point-in-time selection, uncertainty diagnostics, missing inputs, atomic output, and dashboard freshness/safety validation. These are integration tests using controlled fixtures, not a claim that current market datasets have been validated.


## Phase I local snapshot provenance registry

Phase I adds an offline, hash-chained JSONL ledger for project-local observations of exact CSV bytes. See `docs/PHASE_I_SNAPSHOT_PROVENANCE.md` for scope, limitations, and registration commands. The ledger records `registered_at_utc`; it does not retroactively establish upstream capture time, provider identity, or historical point-in-time availability.

Register snapshots with `scripts/register_research_snapshot.py`, then build the Phase H input with:

    .venv\Scripts\python.exe scripts\build_phase_h_manifest.py --snapshot-registry data\research_snapshot_registry.jsonl

The builder verifies the registry chain and exact path/symbol/timeframe/hash/size matches for every selected asset. BTC's matching record supplies H1 dataset lineage; each asset's matching or unmatched registration state is also preserved in its H2 price-history provenance metadata. A matching record improves local lineage traceability, but `point_in_time_verified` remains false and `source_verification` remains `unknown`; H1 remains blocked. If no exact match exists, filesystem mtime is explicitly described as unverified and is not treated as provenance.
