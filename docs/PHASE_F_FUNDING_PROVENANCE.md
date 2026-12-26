# Phase F — Funding Provenance Contract (Step 5)

Status: **implemented as isolated, storage-agnostic primitives; not integrated**
Scope: research-only. No API calls, database writes, loader changes, or cutover.

## 1. Canonical Manifest Hash

Manifest JSON is serialized as UTF-8 using:

- sorted object keys (sort_keys=True)
- compact separators (comma and colon)
- unescaped Unicode (ensure_ascii=False)
- NaN/Infinity rejected (allow_nan=False)

The digest is SHA-256 over those canonical bytes. It is not a digest of the original pretty-printed JSON text. A canonical digest proves that the parsed manifest body has not changed under this serialization contract; it does not prove market-data authenticity, completeness, or correctness.

## 2. Raw Funding Response Provenance

Every future retrieval batch should retain, outside the existing V2 table until a reviewed migration:

- exchange and settlement currency
- exact endpoint and request window
- symbol / contract identifier
- UTC fetch timestamp
- exact raw response bytes (or immutable object-store reference)
- SHA-256 of those exact bytes and byte length
- deterministic source identifier derived from request identity and response digest

The hash is a content-integrity identifier. It is not independent proof that the response originated from Gate.io. Source authenticity requires transport/source controls and reproducible request evidence.

app.market.funding_provenance.build_funding_source_provenance implements the metadata envelope only. It does not fetch or persist the response.

## 3. Contract Metadata Snapshot

Gate.io contract metadata includes type, quanto_multiplier, funding_interval, funding_next_apply, and config_change_time. Preserve the raw provider vocabulary (direct / inverse) and values.

Do not silently map provider type into ATLAS contract_type. The current V2 enum is UNKNOWN, linear_perpetual, inverse_perpetual; an explicit, reviewed mapping contract is required before using a non-UNKNOWN value.

config_change_time may be retained as the provider's configuration-change timestamp. It is not, by itself, proof that the currently retrieved metadata describes a historical funding settlement. A current contract response must not be retroactively applied to all 179 days of legacy rows. Until archived time-valid contract snapshots exist, set historical_applicability_verified=false.

funding_next_apply is a current forward-looking timestamp, not a historical settlement timestamp.

## 4. Proposed V2+ storage additions (not applied)

Prefer separate immutable tables rather than widening funding rows with repeated metadata:

### funding_source_batches
- source_id primary key
- exchange, settlement, endpoint, symbol
- requested_from_utc_s, requested_to_utc_s
- fetched_at_utc
- raw_response_uri (nullable)
- raw_response_sha256, raw_response_byte_length
- transport / api_version
- authenticity_status (default UNKNOWN; never auto-promote to VERIFIED)

### funding_contract_snapshots
- snapshot_id primary key
- exchange, settlement, contract_name
- raw_contract_type
- normalized_contract_type (UNKNOWN until mapping approved)
- quanto_multiplier
- funding_interval_seconds
- funding_next_apply_utc
- config_change_time_utc
- observed_at_utc
- effective_from_utc (nullable)
- raw_response_sha256
- historical_applicability_verified (default 0)

### Funding row linkage
Each funding row should link to the source batch that supplied it. Contract metadata should be joined by an explicit validity interval, never by “latest snapshot”.

## 5. Acceptance criteria before any cutover

1. Raw API response bytes are retained or durably referenced; SHA-256 and byte length are reproducible.
2. Source batch IDs are unique, deterministic, and linked to every imported funding row.
3. Contract provider fields are preserved verbatim and normalized only through tested mapping rules.
4. Contract snapshots have explicit observed/effective times; historical joins cannot use a future snapshot.
5. Canonical Manifest digest has golden-vector tests and documented serialization.
6. Coverage, duplicates, timestamp precision, gaps, and symbol parity are independently audited.
7. One-year coverage is demonstrated for every required symbol; no inference from a 179-day sample.
8. Manifest quality remains INCOMPLETE and authenticity remains unverified until all applicable gates pass.
9. atlas.db, market_feed.sqlite, RiskState, StrategyEngine, broker, order routing, and execution remain outside the migration scope.

## 6. Implementation boundary

The current implementation adds only pure Python helpers and unit tests. It does not modify funding_history.py, the V2 database, Legacy Funding DB, atlas.db, or market_feed.sqlite. No network requests are made.

## 7. Provider references

- Gate.io API v4 Futures documentation: https://www.gate.com/docs/developers/apiv4/en/futures/
- Contract schema documents provider type values direct / inverse, quanto_multiplier, funding_interval (seconds), funding_next_apply, and config_change_time.
- Funding-rate response schema documents t as Unix seconds and r as the funding rate.
- These references describe the current API contract; they do not establish historical contract metadata for the legacy 179-day sample.
