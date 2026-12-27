# Phase K — Gate.io Funding Source-Vintage Bridge

## Objective

Phase K adds a narrow bridge from the existing Phase F opt-in Gate.io funding-history collector into the Phase J content-addressed source-vintage registry. It reuses the collector's exact raw response bytes, request parameters, response hash, source identity, and normalized records rather than creating a parallel provider client.

## Architecture and safety boundary

New module: app.analysis.source_adapters.gateio_funding

Public function: capture_gateio_funding_source_batch(batch, ...)

The function accepts one already-captured source batch from collect_funding_history(..., include_provenance=True). It performs no network request, does not open SQLite, does not write atlas.db, market_feed.sqlite, or the Phase F funding databases, and does not modify MarketFeedService or scheduled collection.

The adapter writes only:
- one content-addressed raw response object under data/research_source_vintages/objects/;
- one append-only record in data/research_source_vintages.jsonl.

The source-vintage record's first_seen_at_utc is assigned by Phase J when this adapter captures the bytes. The collector's fetched_at_utc is preserved separately as collector_fetched_at_utc with status LOCAL_COLLECTOR_REPORTED_UNVERIFIED; it is not used to backdate first-seen time or by the as-of resolver. Gate.io source authenticity remains unverified.

## Validation performed before capture

- Requires Gate.io funding-rate provenance from the public REST channel and the expected endpoint.
- Recomputes the provenance identity and exact raw-response SHA-256/byte length.
- Validates request parameters against the symbol and declared range.
- Parses the exact raw JSON and re-derives normalized funding rows; the supplied normalized records must match.
- Fingerprints the canonical endpoint + request parameters. Re-fetches of the same query share a logical record ID; changed response bytes are appended via `revision_of_latest=True`, resolving the latest revision atomically inside the Phase J registry lock (eliminating TOCTOU races between reading and writing).
- Captures the exact original response bytes, not reserialized JSON.

## Example usage

This is an explicit opt-in workflow; the following collector call is the only part that performs network access:

    import asyncio
    from app.market.funding_history import collect_funding_history
    from app.analysis.source_adapters.gateio_funding import capture_gateio_funding_source_batch

    payload = asyncio.run(collect_funding_history(
        ("BTCUSDT",),
        from_timestamp=1760000000,
        to_timestamp=1760600000,
        include_provenance=True,
    ))
    if payload["errors"]:
        raise RuntimeError(payload["errors"])
    for batch in payload["source_batches"]:
        capture_gateio_funding_source_batch(batch)

The adapter itself is offline and may also be called directly by a future orchestrator. No scheduled feed is wired to it.

## Validation

Tests use synthetic Gate.io response bytes and do not call a live API or open a database. They cover exact response integrity, normalized-record consistency, request fingerprinting, idempotent re-capture, revision linkage, and rejection of inconsistent provenance.

## Non-goals

This bridge does not verify Gate.io authenticity, prove provider publication time, establish historical availability before local capture, validate Gate.io pagination boundary semantics, or enable any trading or execution path. Phase H's H1 gate remains blocked until genuine point-in-time evidence and study-design requirements are independently met.
