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

## Run

```powershell
E:\ATLAS\.venv\Scripts\python.exe scripts\run_phase_h_integration.py --input reports\research\phase_h_input_latest.json --output reports\research\phase_h_unified_latest.json
```

The runner writes one JSON artifact atomically. The default output is `reports/research/phase_h_unified_latest.json`. It never reads or writes `atlas.db` or `market_feed.sqlite`.

## Component semantics

- H1: `READY_FOR_HUMAN_REVIEW` or `BLOCKED`; the bridge receives `PASS` only when H1's explicit `passed` field is true.
- H2: convention status is preserved; exact normalized-price alignment runs only when full price history is supplied and conventions permit it.
- H3: timeline validation and as-of alignment run only when both events and cutoffs are supplied. Otherwise status is `NOT_RUN`.
- H4: each supplied diagnostic is computed from its raw inputs. Missing inputs remain absent; uncertainty is diagnostic and never a pass/fail gate.
- H5: uses exact review IDs, exact claim text, and the repository's reviewed source assessments. Caller-supplied uncertainty metadata is preserved without recomputation.
- H6: a blocked component blocks the unified report; otherwise it remains `REVIEW_REQUIRED`. There is no composite score and `deployment_ready` is always false.

## Dashboard

The read-only dashboard exposes `GET /api/phase-h-report` and a Phase H card. It reads the generated JSON artifact only; it does not run research from a web request. Missing artifacts are shown as `NOT_AVAILABLE`. Report status and freshness status are separate so a stale report cannot overwrite a component's actual status.

## Validation

Focused tests cover the orchestration path, blocked H1 propagation, H2 price alignment, H3 point-in-time selection, uncertainty diagnostics, missing inputs, atomic output, and dashboard freshness/safety validation. These are integration tests using controlled fixtures, not a claim that current market datasets have been validated.
