# Phase F / Step 17 — Adaptive Pagination and Recovery

## Scope and safety boundary

This step adds an opt-in, mock-tested adaptive pagination helper. It does not wire the helper into the production collector or feed service. No live Gate.io request, database migration, persistent checkpoint, scheduled task, or cutover was performed. The helper is deliberately unavailable unless its caller explicitly passes `boundary_semantics="inclusive"`.

## Implementation

- Added `FundingResponseLimitReached`, a typed signal for a response whose item count reaches the requested API limit.
- Added `fetch_symbol_with_provenance_adaptive()` for an explicitly bounded time range.
- On a saturated response, the helper recursively bisects the interval and retries the two child ranges.
- Each successful leaf retains its exact raw response, provenance, request parameters, and normalized records.
- Results are returned only after every leaf succeeds. If either child fails, the helper raises and returns no partial aggregate.
- A one-second range that remains saturated fails closed; recursion is bounded by a validated maximum depth.
- The ordinary collector remains unchanged and does not invoke adaptive pagination.

## Critical unresolved provider contract

Gate.io's public API documentation describes `from` and `to` as Unix-second parameters but does not conclusively document inclusive/exclusive boundary semantics. The recursive partition currently assumes inclusive bounds, using disjoint integer-second ranges `[start, midpoint]` and `[midpoint + 1, end]`. The explicit acknowledgement parameter is a safety gate, not evidence that the provider contract has been verified.

Therefore, the helper is not approved for live collection until a controlled boundary-contract test establishes behavior for events exactly at the lower bound, upper bound, and split point. No such live test was run in this step.

## Recovery semantics

- In-memory recursion is failure-atomic: no aggregate result is exposed until all leaf requests succeed.
- Collector-level symbol accumulation remains failure-atomic: batches are published only after every window for that symbol completes.
- There is no durable per-window checkpoint in this step. After process restart, the safe recovery behavior is to retry the entire requested symbol range; previously completed in-memory leaves are intentionally not treated as durable progress.
- A future durable checkpoint must live in an isolated acquisition-control store, carry request-range identity and source-response hashes, and be committed atomically with the corresponding acquired leaf evidence. It must not be added to `atlas.db` or `market_feed.sqlite` without a separate approved design and migration.

## Mock tests

Added tests for:
1. Saturated parent response splitting into two complete leaf responses.
2. Exact raw-response evidence retained per successful leaf.
3. Explicit boundary-semantics acknowledgement required before any request.
4. Failure in the second child prevents a partial result from being returned.
5. Saturation at a one-second range terminates with a typed error.

## Verification

Focused regression and syntax checks are recorded in the Step 17 completion note after execution. No live API or database writes are part of the test plan.

## Execution results

- `compileall -q app tests`: passed.
- Focused regression across provenance v2 store, migration, provenance store, provenance builder, funding history, and market-feed service: **67 passed in 13.30s**.
- Read-only Shadow DB verification: SHA-256 `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`; `integrity_check=ok`; zero foreign-key violations; 1,614 funding rows; 3 manifests; tables remain `funding_partition_manifest` and `funding_rates_v2`.
- No write was made to the Shadow DB, `atlas.db`, or `market_feed.sqlite`.
