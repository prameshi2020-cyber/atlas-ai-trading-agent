# Phase J — Source Vintage Capture and As-of Resolution

## Scope

Phase J adds a provider-agnostic, append-only source-vintage ledger for exact raw research artifacts. Each capture stores content-addressed bytes and records a locally assigned `first_seen_at_utc`, source declaration, endpoint, instrument/timeframe, request fingerprint, retrieval tool/version, optional source version ID, and optional provider-declared publication timestamp.

The ledger is separate from `atlas.db`, `market_feed.sqlite`, and the Phase I local snapshot registry. It is research-only: no network client, exchange connection, broker, strategy, risk-state, or execution interface is added.

## Time semantics

- **Observation/event time**: when the underlying market observation pertains to; this is inside the raw payload and is not the capture time.
- **Provider publication time**: optional `published_at_utc`; retained as `PROVIDER_DECLARED_UNVERIFIED`, never treated as proof of when ATLAS could access the data.
- **First-seen time**: `first_seen_at_utc`; assigned by the capture process at ingestion and cannot be supplied/backdated by the caller.
- **Collector-reported fetch time**: optional `collector_fetched_at_utc`; preserved as `LOCAL_COLLECTOR_REPORTED_UNVERIFIED`, checked not to be later than first-seen, and never used by the as-of resolver. Older Phase J records without this optional field remain valid.
- **Decision cutoff**: `decision_cutoff_utc`; the as-of resolver only returns a version whose first-seen time is no later than this cutoff.

The first-seen time proves only that this local process recorded these bytes at that time, subject to host clock and local ledger integrity. It does not authenticate the upstream provider, attest to a trusted clock, prove the source's publication history, or establish historical availability before the recorded capture. Every record therefore keeps `point_in_time_verified=false`.

## Capture an artifact

From `E:\\ATLAS`, capture an exact saved response or source file:

```powershell
.venv\\Scripts\\python.exe scripts\\capture_source_vintage.py `
  --file path\\to\\exact-response.json `
  --logical-record-id BTCUSDT-1h-2026-12-27 `
  --provider "Declared provider" `
  --source-endpoint "/market/ohlcv" `
  --instrument BTCUSDT --timeframe 1h `
  --retrieval-tool "provider-export" --retrieval-version "1.0" `
  --request-fingerprint "sha256-of-canonical-request-parameters"
```

A correction must extend the latest version for that logical record:

```powershell
.venv\\Scripts\\python.exe scripts\\capture_source_vintage.py ... --revision-of sv-<latest-version-id>
```

The exact bytes are stored under `data\\research_source_vintages\\objects\\<sha256>.bin`. The JSONL ledger is `data\\research_source_vintages.jsonl`. Both the record chain and every stored artifact hash are verified when loading.

## As-of resolution

Use `load_source_vintage_registry()` followed by `resolve_source_vintage_as_of(records, logical_record_id=..., decision_cutoff_utc=...)`. It selects the latest revision observed at or before the cutoff; returns `None` if none was observed; rejects timezone-naive cutoffs and any duplicate first-seen timestamps across the complete eligible history. Equivalent timezone offsets are normalized to UTC. A future correction is excluded from earlier cutoffs.

## Revision and integrity rules

- A logical record's first version has no parent. Every later version must name the current latest `version_id` in `revision_of`, or pass `revision_of_latest=True` to resolve the latest parent atomically while holding the registry lock. Passing both `revision_of` and `revision_of_latest=True` is rejected as mutually exclusive.
- Registry reads acquire the process lock when the ledger exists (using a non-blocking retry loop with `msvcrt.LK_NBLCK` on Windows); `capture_source_vintage()` uses an unlocked internal helper inside the write lock to avoid non-re-entrant deadlock.
- Version records are append-only and hash-chained. The loader enforces record version 1, an exact required-field schema (plus optional paired `collector_fetched_at_utc` and `collector_timestamp_status` fields), identity-derived version IDs, provenance status invariants, and a content-addressed artifact path; modified/missing bytes fail closed.
- Re-importing identical bytes and metadata is idempotent. A changed version requires explicit revision linkage.
- Clock monotonicity and version-ID uniqueness are checked before a new content-addressed artifact is persisted, preventing validation failures from leaving unreferenced objects.
- Hash chains are tamper-evident, not tamper-proof against an administrator able to rewrite the ledger and its history.
- Provider labels, source version IDs, request fingerprints, and publication timestamps are declarations unless separately authenticated.

## Relationship to Phase H

This is an enabling provenance primitive, not a Phase H gate override. Existing Phase I local registrations remain local observations only. Existing archived CSVs are not retroactively ingested or assigned historic capture times. Do not change H1's `point_in_time_verified` or `source_verification` flags based solely on this ledger.

## Validation

Focused tests cover content-addressed capture, publication-vs-observation semantics, as-of cutoff selection, future-revision exclusion, revision parent enforcement, idempotency, registry tampering, artifact tampering/missing artifacts, newline and blank-line handling, database-path rejection, symlink escape rejection, clock-failure artifact ordering, timezone-offset equivalence, and CLI help behavior. These tests validate software behavior, not market-data authenticity or strategy performance.
