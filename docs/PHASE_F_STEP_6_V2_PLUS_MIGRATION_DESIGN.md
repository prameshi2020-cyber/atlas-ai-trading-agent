# Phase F — Step 6: V2+ Provenance Storage Design

Status: **design only — not implemented**
Target: isolated Shadow DB `data/derivatives/funding_history_v2.sqlite`
Non-goals: no API requests, ingestion, schema changes, data backfill, loader integration, cutover, or changes to protected databases / trading components.

## 1. Verified starting point

Read-only inspection on 2026-12-24 confirmed:
- `funding_rates_v2`: 1,614 rows; composite PK `(exchange, contract_type, symbol, funding_time_utc_ms)`.
- `funding_partition_manifest`: 3 rows.
- `source_id` and `raw_file_sha256` already exist on funding rows, but are NULL for the legacy snapshot.
- `source_id` also exists on the manifest.
- No source-batch or contract-snapshot table currently exists.
- `PRAGMA integrity_check` = `ok`; `foreign_key_check` returned no rows.
- Current compatibility view is a projection of the V2 funding table.

The current schema is therefore additive-compatible at the logical level, but existing source columns do not provide full many-to-many provenance or time-valid contract metadata.

## 2. Source batch model

Proposed table: `funding_source_batches`.

One row represents one exact provider response for one request window. Suggested fields:
- `source_id TEXT PRIMARY KEY`
- `exchange TEXT NOT NULL`, `settlement TEXT NOT NULL`
- `dataset TEXT NOT NULL`, `endpoint TEXT NOT NULL`
- `symbol TEXT NOT NULL`, `provider_contract TEXT`
- `request_params_json TEXT NOT NULL` (canonical JSON)
- `requested_from_utc_s INTEGER`, `requested_to_utc_s INTEGER`
- `fetched_at_utc TEXT NOT NULL`
- `raw_response_uri TEXT` (immutable retained object/file reference)
- `raw_response_sha256 TEXT NOT NULL`
- `raw_response_byte_length INTEGER NOT NULL`
- `transport TEXT`, `api_version TEXT`
- `authenticity_status TEXT NOT NULL DEFAULT 'UNKNOWN'`
- `retention_status TEXT NOT NULL`

Constraints: non-empty identifiers; positive byte length; valid SHA-256 shape; valid request range; authenticity enum constrained to UNKNOWN / REVIEW_REQUIRED / VERIFIED / REJECTED. VERIFIED must require a separate reviewed process and must never be set merely because a hash matches.

The SHA-256 identifies exact response bytes; it does not authenticate the provider. Keep raw bytes in immutable storage (or a durable object reference), not only the digest. A missing URI must be represented explicitly as NOT_RETAINED and blocks provenance-complete acceptance.

The current helper's `source_id` includes `fetched_at_utc`. Treat it as an identifier for an exact retrieval event, not as a content-deduplication key. Use `raw_response_sha256` for byte-level deduplication. Repeated fetches at different times may correctly create distinct batch IDs even when their response bytes match.

## 3. Funding-row to source-batch relationship

Do **not** rely on the nullable single `funding_rates_v2.source_id` column as the complete provenance relation. One logical funding event can be observed in multiple independent retrieval batches (overlapping windows, retries, or later verification).

Proposed bridge table: `funding_row_source_links`:
- funding logical key: `exchange`, `contract_type`, `symbol`, `funding_time_utc_ms`
- `source_id TEXT NOT NULL`
- optional `row_payload_sha256 TEXT` for the normalized row representation
- `linked_at_utc TEXT NOT NULL`
- primary key over the full funding key plus `source_id`
- foreign key to `funding_rates_v2` composite primary key
- foreign key to `funding_source_batches(source_id)`

This creates a many-to-many relation and prevents dangling links when foreign-key enforcement is enabled. Keep the existing funding-row `source_id` as legacy/primary-source compatibility metadata only; the bridge table is authoritative for complete provenance. Legacy rows remain unlinked until an actual source response can substantiate them. Never fabricate source links from the legacy SQLite file hash.

## 4. Contract snapshot model

Proposed table: `funding_contract_snapshots`:
- `snapshot_id TEXT PRIMARY KEY`
- `exchange TEXT NOT NULL`, `settlement TEXT NOT NULL`
- `contract_name TEXT NOT NULL`
- `raw_contract_type TEXT` (provider vocabulary preserved verbatim)
- `normalized_contract_type TEXT NOT NULL DEFAULT 'UNKNOWN'`
- `quanto_multiplier REAL`
- `funding_interval_seconds INTEGER`
- `funding_next_apply_utc TEXT`
- `config_change_time_utc TEXT` (provider field, preserved as observed)
- `observed_at_utc TEXT NOT NULL`
- `effective_from_utc TEXT`, `effective_to_utc TEXT`
- `validity_basis TEXT NOT NULL DEFAULT 'UNKNOWN'`
- `historical_applicability_verified INTEGER NOT NULL DEFAULT 0`
- `source_id TEXT` (FK to source batch when the exact contract response is retained)
- `raw_response_sha256 TEXT NOT NULL`

Critical temporal rule: `observed_at_utc` is when ATLAS saw the response. `config_change_time_utc` is a provider field. Neither may automatically be treated as a verified validity boundary. Keep `effective_from_utc` and `effective_to_utc` NULL unless provider semantics and the relevant historical interval have been independently established. In particular, do not infer historical validity from the latest contract response.

Use normalized ATLAS contract types only after a separately reviewed, tested provider-to-ATLAS mapping. Until then preserve raw provider values and use UNKNOWN.

A historical funding-to-contract join is permitted only when:
1. the snapshot validity basis is explicitly approved;
2. the funding timestamp falls in the half-open interval [effective_from, effective_to);
3. the snapshot is not from the future relative to the funding event;
4. no conflicting/overlapping verified snapshot exists for the same exchange, settlement, and contract.

Otherwise the join result must be UNKNOWN / UNRESOLVED, not “latest snapshot”.

## 5. Manifest and batch semantics

A manifest partition may cover multiple source batches. Therefore a single `source_id` on `funding_partition_manifest` is insufficient as a complete batch inventory. A later migration should add a separate manifest-to-batch bridge (partition logical key plus source_id), or store a canonical, validated batch-ID list in the manifest body with an explicit schema version.

Do not change the existing manifest hash contract in place. Any new manifest schema must include its schema version and canonicalization version in the hashed body. Keep `manifest_hash_scope='manifest_body_integrity_only'` until independent authenticity and completeness gates pass.

## 6. Migration shape (future proposal; not approved or executed)

Preferred approach is a new, versioned migration against a verified backup of the isolated Shadow DB:
1. Verify baseline hashes, row counts, schema, integrity, and foreign-key state.
2. Create the source-batch, contract-snapshot, and bridge tables in one transaction.
3. Add indexes for batch lookup, funding-key lookup, and contract validity lookup.
4. Do not populate source links for the 1,614 legacy rows; their original raw responses are unavailable.
5. Validate FK enforcement, uniqueness, overlap detection, deterministic IDs, raw-byte hash/length, and rollback behavior.
6. Re-run exact row parity against the legacy DB and confirm the original funding rows and compatibility view are unchanged.
7. Record post-migration DB hash and a migration manifest; keep all quality/authenticity states conservative.

No migration should be run until the user explicitly approves the DDL/write operation after reviewing the final migration plan.

## 7. Required code corrections before ingestion integration

- Preserve Gate.io `config_change_time` as provider metadata, but stop assigning it to `effective_from_utc` automatically. The latter must remain NULL until validity semantics are verified.
- Capture `response.content` before JSON parsing; the current collector parses `response.json()` and discards the exact response bytes needed for provenance.
- Pass the exact request parameters, endpoint, settlement, fetch timestamp, and raw response bytes to the provenance helper.
- Keep ingestion and storage as separate explicit operations; no implicit database writes from collection.
- Validate integer timestamp inputs without accepting floats, strings, or booleans by accident.
- Make the provider response and normalized-row hashes distinct fields with distinct documented meanings.

## 8. Acceptance gates before any cutover

- Raw response bytes are retained durably; hash and byte length reproduce exactly.
- Every newly ingested funding row has at least one valid source-link record.
- Re-fetches can add provenance links without overwriting prior source evidence.
- Contract metadata is preserved verbatim; normalized types remain UNKNOWN absent approved mapping.
- No historical contract join occurs without an approved validity interval.
- Manifest-to-batch coverage is complete and independently auditable.
- One-year funding coverage is demonstrated per required symbol; current 179-day legacy coverage is not extrapolated.
- Legacy parity, no-duplicate checks, timestamp precision, gaps, FK checks, integrity check, and rollback tests all pass.
- Shadow remains isolated. `atlas.db`, `market_feed.sqlite`, RiskState, StrategyEngine, broker, order routing, and execution remain untouched.

## 9. Current implementation boundary

This document records a design only. No database or source code was modified during Step 6. The Shadow DB was opened read-only for schema, row-count, integrity, and foreign-key inspection.