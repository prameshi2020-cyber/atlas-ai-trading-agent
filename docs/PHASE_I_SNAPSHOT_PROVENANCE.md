# Phase I — Local Snapshot Provenance Registry

## Purpose and limits

Phase I adds an offline, append-only JSONL ledger for exact local research CSV snapshots. It records a project-local observation time and a hash-chained description of the bytes that were registered.

**It does not prove the original upstream capture time, upstream source identity, source revision history, or that the data was available to ATLAS at any earlier historical decision time.** Registration is performed now, so `registered_at_utc` is the time the project registered and observed the exact bytes—not a retroactive capture timestamp. The ledger is tamper-evident through a SHA-256 hash chain, not tamper-proof against an administrator who can rewrite the ledger and its Git history.

The registry is separate from `atlas.db` and `market_feed.sqlite`. No database, network, exchange, broker, strategy, risk-state, or execution surface is used.

## Record contents

Each record includes:

- Caller-supplied snapshot ID, symbol, timeframe, declared source, and ingest/capture tool label/version.
- Canonical project-relative CSV path, SHA-256 of exact file bytes, byte size, row count, UTC timestamp range, and schema fingerprint.
- `registered_at_utc`, `previous_record_hash`, and `record_hash`.

The writer uses a process lock (using a non-blocking retry loop with `msvcrt.LK_NBLCK` on Windows to avoid mandatory byte-range lock collisions during concurrent access), validates the existing chain via an unlocked internal helper before appending, flushes and fsyncs the appended record, and refuses malformed or tampered ledgers. Public `load_snapshot_registry()` acquires the same lock when reading an existing ledger. CSV registration requires strictly increasing timezone-aware timestamps, non-empty numeric finite OHLCV values, positive prices (`open`, `high`, `low`, `close > 0`), valid candle geometry (`high >= max(open, close)` and `low <= min(open, close)`), and non-negative volume (`volume >= 0`). Registry loading enforces `record_version=1`, all immutable fields, lowercase 64-character SHA-256 values, non-negative byte size, positive row count, valid UTC ranges, and safe relative paths before accepting the hash chain. Re-registering the same ID with identical immutable metadata is idempotent; reusing an ID for changed bytes or metadata fails. There is no update/delete API.

## Register a local snapshot

From `E:\ATLAS`, run one command per CSV. Example:

```powershell
.venv\Scripts\python.exe scripts\register_research_snapshot.py `
  --file data\research_ohlcv_ext\BTCUSDT_1h.csv `
  --root data\research_ohlcv_ext `
  --snapshot-id BTCUSDT-1h-archive-v1 `
  --symbol BTCUSDT --timeframe 1h `
  --source "local archive; upstream provider unverified" `
  --capture-tool "ATLAS manual registration" --capture-version "1.0"
```

The default ledger is `data\research_snapshot_registry.jsonl`. Use a new snapshot ID when the bytes or declared metadata change. Do not invent upstream capture dates; they are not accepted as registration timestamps.

## Use the ledger with Phase H

```powershell
.venv\Scripts\python.exe scripts\build_phase_h_manifest.py --snapshot-registry data\research_snapshot_registry.jsonl
.venv\Scripts\python.exe scripts\run_phase_h_integration.py
```

The builder verifies the complete hash chain and matches every selected symbol CSV independently by exact relative path, symbol, timeframe, SHA-256, and byte size. The BTC evidence dataset uses its matching registration timestamp and record ID/hash in the source description. Each symbol's `comparability.price_history.<SYMBOL>.snapshot_provenance` also carries its match status, snapshot ID, record hash, registration time, byte hash, and size. If no exact record matches, that symbol is explicitly marked `UNREGISTERED_LOCAL_ARCHIVE`; the BTC evidence section retains the legacy filesystem mtime field only for schema compatibility and labels it as unverified. Mtime is not provenance. Each source CSV is read once per manifest build; the same immutable byte buffer supplies parsing, hashing, and size checks.

Even with a matching record, the builder deliberately leaves `point_in_time_verified=false` and `source_verification=unknown`. H1 and the overall Phase H report therefore remain blocked until genuine upstream source/vintage evidence, historical system-availability evidence, and the required study design are supplied. Do not flip these flags manually.

## Validation

Focused tests cover registration, idempotency, conflicting IDs, chain tampering, malformed registries, path boundaries, exact-file matching, and Phase H builder integration. These are software-integrity tests, not proof that an external data provider or historical market feed is authentic.
