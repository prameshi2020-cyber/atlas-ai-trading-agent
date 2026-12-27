# ATLAS Research Experiment Store

## Purpose

`app.analysis.experiment_store.ResearchExperimentStore` persists completed research-gate outcomes and candidate-level evaluation summaries in a dedicated SQLite database. The default location is `data/research_experiments.db`.

This store is distinct from market and trading state. It must never open or write to `atlas.db` or `market_feed.sqlite`. The constructor resolves the supplied path before checking protected filenames, so ordinary symlink aliases to either protected database are rejected.

## Persistence contract

- `record_outcome` writes one research outcome in a single transaction.
- `record_batch` writes the complete batch in one transaction. A validation, serialization, uniqueness, or integrity failure rolls back the entire batch.
- Re-recording an identical run is idempotent.
- A run ID collision with a different serialized payload is rejected; existing evidence is never silently retained in place of a conflicting run.
- Candidate rows are checked for identical content when an existing run is replayed.
- Both `research_runs` and `candidate_results` have SQLite triggers that reject UPDATE and DELETE operations. The ledger is append-only through the supported database interface.
- WAL mode and a bounded busy timeout support concurrent readers and serialized writers. This is not a distributed database or a multi-host consensus mechanism.

## Query contract

The read APIs validate positive integer limits (booleans are rejected), non-empty optional symbol/timeframe filters, and explicit boolean `accepted_only` values. `get_run(run_id)` retrieves the full immutable outcome payload and candidate rows using a validated SHA-256 run ID. Results are returned as plain dictionaries; Markdown export is a presentation view over the stored leaderboard.

## What this store proves — and does not prove

The store preserves research outcome payloads and the request, dataset, configuration, and candidate evaluation fingerprints already supplied by the research pipeline.

It does not independently authenticate upstream market data, prove historical point-in-time availability, establish that a research result is profitable, or authorize deployment or execution. A stored approval/verdict is an audit record of the research gate's output at that time, not an instruction to trade.

## Validation

`tests/test_experiment_store.py` covers protected-path rejection (including symlink aliases), idempotency, run-ID collision handling, batch atomicity, append-only SQL triggers, and strict query argument validation. Tests use temporary databases and synthetic outcomes; they do not access production databases.
