# Phase F — Step 7: Raw Response Capture and Provenance Helper Corrections

Status: **implemented as opt-in, memory-only capture; no persistence or ingestion integration**
Date: 2026-12-24

## 1. Scope and safety boundary

This step corrects provenance semantics and adds an explicit fetch primitive that retains exact response bytes in memory for a caller. It does not activate a new API workflow, write any database, save raw responses to disk/object storage, modify the feed service call path, or change the Shadow schema.

The existing `collect_funding_history(...)` behavior remains the default. Provenance capture is opt-in via `include_provenance=True`; no current caller was changed to enable it.

## 2. Changes

### `app/market/funding_provenance.py`
- Contract `config_change_time` is preserved as `config_change_time_utc`.
- `effective_from_utc` and `effective_to_utc` now remain NULL until validity semantics are independently reviewed.
- `validity_basis` is explicitly UNKNOWN.
- Requested time bounds must be positive integer Unix timestamps; booleans, floats, and strings are rejected.
- Numeric metadata parsing rejects booleans and does not silently truncate float values for integer timestamp/interval fields. Digit-only provider strings remain accepted.

### `app/market/funding_history.py`
- Added `fetch_symbol_with_provenance(...)`.
- The function captures `response.content` before JSON decoding, parses those exact bytes, computes the raw-byte SHA-256 and byte length, and returns both the provenance envelope and raw bytes to the caller.
- The response endpoint, symbol, settlement, request window, and fetch timestamp are included in the provenance envelope.
- The original `fetch_symbol(...)` remains a compatibility wrapper returning normalized rows.
- Added opt-in `include_provenance=True` to `collect_funding_history(...)`; this returns a `source_batches` collection containing provenance, request parameters, and raw response bytes in memory.
- The opt-in result explicitly labels raw bytes as `raw_bytes_in_memory_not_persisted`. It must not be treated as durable provenance until a separately approved persistence layer exists.
- Time-window and request argument validation is strict for integer Unix timestamps.

## 3. Important limitations

- No raw response bytes are persisted by this step. Process exit loses the in-memory bytes unless a caller explicitly retains them.
- No current feed-service caller enables provenance mode.
- No source-batch rows, source links, or contract snapshots are written.
- The source hash proves byte-level identity only; it does not independently authenticate Gate.io.
- Contract metadata collection and historical validity verification remain out of scope.
- The legacy rows cannot be retroactively assigned source IDs because their original raw responses are unavailable.

## 4. Tests

Focused command:
`python -m pytest tests/test_funding_provenance.py tests/test_funding_history.py -q`

Result: **20 passed**.

Coverage includes exact raw-byte hashing, response byte length, compatibility fetch behavior, opt-in collector behavior, invalid timestamp rejection, strict contract metadata parsing, and non-inference of contract validity intervals.

The full repository suite was started but not completed; only the focused Funding/Provenance test set is certified for this step.

## 5. Next gate

Before any durable provenance capture:
1. Review an immutable raw-response storage design and retention policy.
2. Approve an isolated Shadow DB migration separately.
3. Add source-batch and many-to-many source-link persistence with rollback tests.
4. Keep API provenance mode disabled in the live feed service until storage and audit gates pass.

No API calls, downloads, database writes, schema changes, or cutover were performed as part of this implementation.