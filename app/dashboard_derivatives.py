"""Read-only loader for the latest derivatives intelligence snapshot."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.market.derivatives import analyze_snapshot, DerivativesSnapshot

DEFAULT_DERIVATIVES_PATH = Path(__file__).resolve().parents[1] / "data" / "derivatives" / "latest.json"
MAX_AGE_SECONDS = 900


def read_derivatives_intelligence(path: str | Path = DEFAULT_DERIVATIVES_PATH) -> dict[str, Any]:
    source = Path(path)
    if not source.is_file():
        return {
            "available": False, "status": "WAITING", "records": [],
            "warnings": ["No derivatives snapshot has been collected yet."],
            "mode": "read_only",
        }
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {"available": False, "status": "INVALID", "records": [],
                "warnings": ["Derivatives snapshot is unreadable or invalid."], "mode": "read_only"}
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return {"available": False, "status": "INVALID", "records": [],
                "warnings": ["Unsupported derivatives snapshot schema."], "mode": "read_only"}
    generated = payload.get("generated_at")
    age = None
    generated_age = None
    now = datetime.now(timezone.utc)
    try:
        stamp = datetime.fromisoformat(generated)
        if stamp.tzinfo is not None and stamp.utcoffset() is not None:
            generated_age = (now - stamp.astimezone(timezone.utc)).total_seconds()
            age = max(0.0, generated_age)
    except (TypeError, ValueError, OverflowError):
        pass
    future_clock_skew = generated_age is not None and generated_age < -300
    stale = age is None or age > MAX_AGE_SECONDS or future_clock_skew
    records = payload.get("records")
    if not isinstance(records, list):
        records = []
    previous_records = payload.get("previous_records")
    if not isinstance(previous_records, list):
        previous_records = []
    previous_by_symbol = {}
    for previous_raw in previous_records:
        if isinstance(previous_raw, dict):
            try:
                previous_snapshot = DerivativesSnapshot(**previous_raw)
                previous_by_symbol[previous_snapshot.symbol] = previous_snapshot
            except (TypeError, ValueError):
                continue
    normalized = []
    for raw in records:
        if not isinstance(raw, dict):
            continue
        try:
            snapshot = DerivativesSnapshot(**raw)
            previous = previous_by_symbol.get(snapshot.symbol)
            price_change = None
            if previous and previous.mark_price and snapshot.mark_price:
                price_change = (snapshot.mark_price / previous.mark_price - 1) * 100
            normalized.append({
                "snapshot": raw,
                "analysis": analyze_snapshot(
                    snapshot, previous=previous, mark_price_change_pct=price_change
                ),
            })
        except (TypeError, ValueError):
            continue
    record_ages = []
    for item in normalized:
        raw_stamp = item["snapshot"].get("stats_timestamp")
        try:
            parsed = datetime.fromisoformat(raw_stamp)
            if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                record_ages.append((now - parsed.astimezone(timezone.utc)).total_seconds())
            else:
                record_ages.append(None)
        except (TypeError, ValueError, OverflowError):
            record_ages.append(None)
    max_record_age = max((max(0.0, value) for value in record_ages if value is not None), default=None)
    record_clock_skew = any(value is not None and value < -300 for value in record_ages)
    if normalized and (
        len(record_ages) != len(normalized)
        or any(value is None for value in record_ages)
        or max_record_age is None
        or max_record_age > MAX_AGE_SECONDS
        or record_clock_skew
    ):
        stale = True
    if age is not None and max_record_age is not None:
        age = max(age, max_record_age)
    errors = payload.get("errors") if isinstance(payload.get("errors"), dict) else {}
    incomplete = any(item["snapshot"].get("data_quality") != "COMPLETE" for item in normalized)
    status = "STALE" if stale else ("PARTIAL" if errors or len(normalized) != len(records) or incomplete else ("HEALTHY" if normalized else "WAITING"))
    warnings = []
    if stale:
        warnings.append("Snapshot or one of its exchange statistics timestamps is stale/missing/future-dated; do not treat it as current market data.")
    if any(item["snapshot"].get("data_quality") != "COMPLETE" for item in normalized):
        warnings.append("One or more symbols have incomplete derivatives fields; missing values are not imputed.")
    if errors:
        warnings.append("Some symbols failed collection: " + ", ".join(sorted(str(k) for k in errors)))
    if not normalized:
        warnings.append("No valid derivatives records are available.")
    return {
        "available": bool(normalized), "status": status, "generated_at": generated,
        "age_seconds": age, "freshness_threshold_seconds": MAX_AGE_SECONDS,
        "provider": payload.get("provider"), "mode": "read_only",
        "records": normalized, "errors": errors, "warnings": warnings,
    }
