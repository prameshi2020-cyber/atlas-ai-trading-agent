# Phase H / Step 3 — Point-in-Time Event Alignment

## Purpose
Prevent look-ahead leakage when joining economic events, news-derived observations, and revised data to market decisions. Occurrence time, publication time, and system availability time are separate fields.

## Contract
- `event_time`: period or instant the event describes; not evidence that the value was known then.
- `published_at`: when the publisher released this vintage.
- `available_at`: when the research system could actually use this vintage after transport, ingestion, and processing latency.
- `market_timestamp`: timestamp of the market observation/bar.
- `market_available_at`: when that market observation became available to the system.
- `decision_at`: the explicit information cutoff for the simulated decision.

A vintage is eligible only when both `published_at <= decision_at` and `available_at <= decision_at`. For each event and cutoff, the latest eligible vintage is selected. Later revisions are excluded even when they describe an earlier event period. Naive timestamps, invalid publication/availability order, duplicate revision identities, and impossible supersession references are rejected.

## Implementation
Implemented in `app.analysis.point_in_time_event_alignment`:
- immutable event-vintage and market-cutoff contracts;
- event timeline validator with revision chronology checks;
- exact as-of event selection per symbol and decision timestamp;
- explicit counts for cutoffs with no eligible events and future vintages excluded;
- no network, storage, scheduler, broker, strategy, RiskState, or execution access.

## Limitations
All timestamps and latency claims are caller-supplied. The module cannot independently prove source publication times, ingestion logs, exchange timestamps, or actual historical system availability. A valid timeline is a structural contract, not proof of data provenance. Event relevance, surprise calculations, semantic news interpretation, and market impact are outside this step. No forward-fill or synthetic event records are created.

All outputs are advisory-only and have no execution authority.
