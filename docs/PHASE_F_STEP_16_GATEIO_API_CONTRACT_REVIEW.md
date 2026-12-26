# Phase F — Step 16: Gate.io Funding API Contract Review

Status: **review complete; conservative range guards implemented**
Date: 2026-12-24

## Official API contract reviewed

Primary reference:
https://www.gate.com/docs/developers/apiv4/en/futures/

The current Gate.io API v4 reference documents:
- Public endpoint: `GET /futures/{settle}/funding_rate`.
- Required query field: `contract`.
- Optional query fields: `limit`, `from`, `to`.
- `from` and `to` are Unix timestamps in seconds.
- Response is a list of records with `t` as Unix seconds and `r` as a string funding-rate value.
- `limit` is the maximum number of records returned in one list.
- The operation does not require authentication.
- Contract metadata includes `funding_interval` in seconds.

The official API reference does not clearly specify whether exact `from` and `to` boundary timestamps are inclusive or exclusive. The code's contiguous inclusive window construction is therefore still a hypothesis pending a controlled provider-side boundary test.

A previous official API reference explicitly states that if the number of records in a requested range exceeds `limit`, only `limit` records are returned. This reinforces the need to fail closed on saturated responses rather than assume a full range was returned:
https://www.gate.com/docs/apiv4/index.html

## Risk identified

The collector previously used 90-day windows based on an 8-hour funding cadence (~270 events per window). Funding intervals vary by contract; a denser schedule can approach or exceed the 1,000-row request limit. A response capped at the requested limit could therefore look syntactically valid while silently omitting records.

## Guards implemented

1. Default historical windows reduced from 90 days to 30 days.
2. Both legacy and provenance fetch paths now reject a response whose raw list length reaches the requested limit. Completeness is ambiguous at that point; the caller must split the range rather than persist it as complete.
3. The provenance validator rejects normalized records earlier than `requested_from` or later than `requested_to`.
4. The collector stages source batches per symbol and publishes them only after all windows for that symbol succeed. If a later window fails, no partial source-batch set or partial normalized records for that symbol is returned.
5. The existing per-response raw-byte and per-run aggregate byte caps remain in force.

## Tests

Added coverage for:
- 30-day contiguous pagination over a 200-day interval;
- rejecting a response that reaches its requested limit;
- rejecting a raw-supported record outside its declared request range;
- discarding already fetched batches when a later window fails;
- preserving the mock-only collector-to-adapter end-to-end path.

Focused Phase F, funding-history, and market-feed-service regression: **63 passed in 12.99 seconds**. Python compileall passed.

## Remaining uncertainty / NO-GO

- Exact boundary inclusivity is not established by the public docs.
- The 30-day window is a conservative default, not a proof of completeness for every possible funding interval.
- A saturated response is rejected; automatic recursive range splitting is not yet implemented.
- Historical contract interval changes cannot be inferred from a current contract snapshot.

No live API calls, production migration, scheduled task changes, or feed wiring were performed. Before any live ingestion, a controlled read-only provider test must establish boundary behavior and the actual maximum interval density, then the adapter must remain behind an explicit feature gate.
