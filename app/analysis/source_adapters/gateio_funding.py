"""Offline bridge from Phase F Gate.io funding batches into Phase J source-vintage storage.

This adapter consumes already-captured in-memory batches. It performs no HTTP
requests and does not open or write SQLite databases. The registry's
first_seen_at_utc is assigned by the Phase J capture process at bridge time;
the collector's fetched_at_utc is validated as batch metadata but is not used
to backdate the as-of availability timestamp.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
from typing import Any, Mapping

from app.analysis.source_vintage import (
    DEFAULT_ARTIFACT_ROOT,
    DEFAULT_REGISTRY,
    capture_source_vintage,
    load_source_vintage_registry,
)
from app.market.funding_history import normalize_funding_rows
from app.market.funding_provenance import (
    build_funding_source_provenance,
    canonical_json_bytes,
)


_ENDPOINT = "/futures/usdt/funding_rate"
_RETRIEVAL_TOOL = "app.market.funding_history.fetch_symbol_with_provenance"
_RETRIEVAL_VERSION = "phase-f-v1"


def _aware_utc(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be an ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{label} must include a timezone offset")
    return parsed.astimezone(timezone.utc)


def _expected_contract(symbol: str) -> str:
    if not symbol.endswith("USDT") or len(symbol) <= 4:
        raise ValueError("Gate.io funding adapter currently supports USDT perpetual symbols only")
    base = symbol[:-4]
    if not base.isalnum():
        raise ValueError("symbol contains unsupported characters")
    return f"{base}_USDT"


def _validate_batch(batch: Mapping[str, Any]) -> tuple[str, str, dict[str, Any], bytes, str, str]:
    if not isinstance(batch, Mapping):
        raise ValueError("source batch must be a mapping")
    provenance = batch.get("provenance")
    params = batch.get("request_params")
    raw_response = batch.get("raw_response")
    records = batch.get("records")
    if not isinstance(provenance, Mapping):
        raise ValueError("source batch provenance must be a mapping")
    if not isinstance(params, Mapping):
        raise ValueError("source batch request_params must be a mapping")
    if not isinstance(raw_response, bytes) or not raw_response:
        raise ValueError("source batch raw_response must be non-empty bytes")
    if not isinstance(records, list):
        raise ValueError("source batch records must be a list")

    symbol = provenance.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip() or symbol != symbol.strip().upper():
        raise ValueError("provenance symbol must be uppercase non-empty text")
    if provenance.get("exchange") != "gateio" or provenance.get("dataset") != "funding_rate":
        raise ValueError("source batch is not a Gate.io funding-rate observation")
    if provenance.get("source_channel") != "gateio_public_rest":
        raise ValueError("source batch must originate from the Gate.io public REST channel")
    if provenance.get("data_authenticity_verified") is not False:
        raise ValueError("Gate.io response authenticity must remain unverified")
    if provenance.get("authenticity_scope") != "response_integrity_only":
        raise ValueError("unexpected source authenticity scope")
    endpoint = provenance.get("endpoint")
    if endpoint != _ENDPOINT:
        raise ValueError("unexpected Gate.io funding endpoint")

    fetched_at = _aware_utc(provenance.get("fetched_at_utc"), "fetched_at_utc")
    requested_from = provenance.get("requested_from")
    requested_to = provenance.get("requested_to")
    for label, value in (("requested_from", requested_from), ("requested_to", requested_to)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise ValueError(f"{label} must be a positive integer or None")
    if requested_from is not None and requested_to is not None and requested_to < requested_from:
        raise ValueError("requested_to must be >= requested_from")

    expected_provenance = build_funding_source_provenance(
        symbol=symbol,
        settlement="usdt",
        endpoint=endpoint,
        requested_from=requested_from,
        requested_to=requested_to,
        fetched_at=fetched_at,
        raw_response=raw_response,
    )
    if dict(provenance) != expected_provenance:
        raise ValueError("Gate.io provenance metadata does not match the exact response bytes")

    expected_contract = _expected_contract(symbol)
    allowed_params = {"contract", "limit", "from", "to"}
    if set(params) - allowed_params:
        raise ValueError("request_params contains unsupported fields")
    if params.get("contract") != expected_contract:
        raise ValueError("request contract does not match provenance symbol")
    limit = params.get("limit")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("request limit must be an integer between 1 and 1000")
    if requested_from is None:
        if "from" in params:
            raise ValueError("request from parameter conflicts with provenance")
    elif params.get("from") != requested_from:
        raise ValueError("request from parameter conflicts with provenance")
    if requested_to is None:
        if "to" in params:
            raise ValueError("request to parameter conflicts with provenance")
    elif params.get("to") != requested_to:
        raise ValueError("request to parameter conflicts with provenance")

    try:
        decoded = json.loads(raw_response)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("raw Gate.io response is not valid JSON") from exc
    expected_records = normalize_funding_rows(
        symbol, decoded, fetched_at=fetched_at.isoformat()
    )
    if records != expected_records:
        raise ValueError("normalized records do not match the exact raw response")

    request_fingerprint = hashlib.sha256(
        canonical_json_bytes({"endpoint": endpoint, "params": dict(params)})
    ).hexdigest()
    logical_record_id = f"gateio:funding:{symbol}:{request_fingerprint}"
    return symbol, logical_record_id, dict(params), raw_response, fetched_at.isoformat(), request_fingerprint


def capture_gateio_funding_source_batch(
    batch: Mapping[str, Any],
    *,
    artifact_root: str | Path = DEFAULT_ARTIFACT_ROOT,
    registry_path: str | Path = DEFAULT_REGISTRY,
) -> dict[str, Any]:
    """Validate and capture one existing Gate.io funding source batch.

    The adapter is deliberately offline: callers must obtain the batch through
    the existing explicit include_provenance=True collector path. This
    function only validates and transfers its exact raw response bytes.
    """
    symbol, logical_id, params, raw_response, fetched_at, request_fingerprint = _validate_batch(batch)
    registry_records = load_source_vintage_registry(
        registry_path, artifact_root=artifact_root
    )
    previous = [
        record for record in registry_records
        if record.get("logical_record_id") == logical_id
    ]
    revision_of = previous[-1]["version_id"] if previous else None

    with tempfile.TemporaryDirectory(prefix="atlas-gateio-source-") as temp_dir:
        raw_file = Path(temp_dir) / "funding-response.json"
        raw_file.write_bytes(raw_response)
        record = capture_source_vintage(
            raw_file,
            logical_record_id=logical_id,
            provider="Gate.io",
            source_endpoint=_ENDPOINT,
            instrument=symbol,
            timeframe="funding_event",
            retrieval_tool=_RETRIEVAL_TOOL,
            retrieval_version=_RETRIEVAL_VERSION,
            request_fingerprint=request_fingerprint,
            collector_fetched_at_utc=fetched_at,
            revision_of=revision_of,
            artifact_root=artifact_root,
            registry_path=registry_path,
        )

    return {
        "record": record,
        "source_id": batch["provenance"]["source_id"],
        "collector_fetched_at_utc": fetched_at,
        "request_params": params,
        "advisory_only": True,
        "execution_authority": "none",
        "database_access": "none",
        "network_access": "none",
    }
