"""Funding provenance primitives for isolated research ingestion.

This module is deliberately storage- and network-agnostic. It does not write
SQLite databases, fetch remote data, or infer historical contract metadata.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any, Mapping


def _utc_iso(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat()


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize JSON using the exact canonicalization contract used by manifests."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_json_sha256(payload: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def raw_response_sha256(raw_response: bytes) -> str:
    if not isinstance(raw_response, bytes) or not raw_response:
        raise ValueError("raw_response must be non-empty bytes")
    return hashlib.sha256(raw_response).hexdigest()


def _positive_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
    else:
        return None
    return parsed if parsed > 0 else None


def build_funding_source_provenance(
    *,
    symbol: str,
    settlement: str,
    endpoint: str,
    requested_from: int | None,
    requested_to: int | None,
    fetched_at: datetime,
    raw_response: bytes,
) -> dict[str, Any]:
    """Describe one exact REST response without claiming source authenticity."""
    normalized_symbol = str(symbol).strip().upper()
    normalized_settlement = str(settlement).strip().lower()
    normalized_endpoint = str(endpoint).strip()
    if not normalized_symbol or not normalized_settlement or not normalized_endpoint:
        raise ValueError("symbol, settlement, and endpoint are required")
    for name, value in (("requested_from", requested_from), ("requested_to", requested_to)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise ValueError(f"{name} must be a positive integer Unix timestamp or None")
    if requested_from is not None and requested_to is not None and requested_to < requested_from:
        raise ValueError("requested_to must be >= requested_from")

    fetched_at_utc = _utc_iso(fetched_at)
    response_hash = raw_response_sha256(raw_response)
    identity = {
        "exchange": "gateio",
        "dataset": "funding_rate",
        "symbol": normalized_symbol,
        "settlement": normalized_settlement,
        "endpoint": normalized_endpoint,
        "requested_from": requested_from,
        "requested_to": requested_to,
        "fetched_at_utc": fetched_at_utc,
        "response_sha256": response_hash,
    }
    source_id = "gateio:funding:" + canonical_json_sha256(identity)[:32]
    return {
        **identity,
        "source_id": source_id,
        "source_channel": "gateio_public_rest",
        "response_byte_length": len(raw_response),
        "data_authenticity_verified": False,
        "authenticity_scope": "response_integrity_only",
    }


def build_contract_snapshot(
    contract: Mapping[str, Any],
    *,
    settlement: str,
    observed_at: datetime,
    raw_response: bytes | None = None,
) -> dict[str, Any]:
    """Preserve Gate.io contract fields; never infer historical applicability."""
    if not isinstance(contract, Mapping):
        raise ValueError("contract must be a mapping")
    normalized_settlement = str(settlement).strip().lower()
    if not normalized_settlement:
        raise ValueError("settlement is required")

    raw_type_value = contract.get("type")
    raw_type = str(raw_type_value).strip().lower() if raw_type_value not in (None, "") else None
    if raw_type not in {"direct", "inverse"}:
        raw_type = raw_type_value.strip().lower() if isinstance(raw_type_value, str) and raw_type_value.strip() else None

    multiplier = _positive_number(contract.get("quanto_multiplier"))
    interval = _positive_int(contract.get("funding_interval"))
    next_apply = _positive_int(contract.get("funding_next_apply"))
    config_change = _positive_int(contract.get("config_change_time"))

    def epoch_iso(value: int | None) -> str | None:
        if value is None:
            return None
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()

    snapshot = {
        "schema_version": 1,
        "exchange": "gateio",
        "settlement": normalized_settlement,
        "contract_name": str(contract.get("name") or "").strip() or None,
        "raw_contract_type": raw_type,
        # No implicit mapping from Gate.io's direct/inverse vocabulary to ATLAS enums.
        "contract_type": "UNKNOWN",
        "quanto_multiplier": multiplier,
        "funding_interval_seconds": interval,
        "funding_next_apply_utc": epoch_iso(next_apply),
        "config_change_time_utc": epoch_iso(config_change),
        "observed_at_utc": _utc_iso(observed_at),
        # Preserve the provider field, but do not assume it defines the start of
        # a verified validity interval without an independently reviewed contract.
        "effective_from_utc": None,
        "effective_to_utc": None,
        "validity_basis": "UNKNOWN",
        "historical_applicability_verified": False,
        "metadata_completeness": (
            "COMPLETE" if raw_type in {"direct", "inverse"} and multiplier is not None and interval is not None
            else "PARTIAL"
        ),
    }
    if raw_response is not None:
        snapshot["raw_response_sha256"] = raw_response_sha256(raw_response)
        snapshot["raw_response_byte_length"] = len(raw_response)
    else:
        snapshot["canonical_metadata_sha256"] = canonical_json_sha256(dict(contract))
    return snapshot
