"""Read-only cross-exchange snapshot loader for the local dashboard."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_CROSS_EXCHANGE_PATH = Path(__file__).resolve().parents[1] / "data" / "derivatives" / "cross_exchange.json"
MAX_AGE_SECONDS = 300


def read_cross_exchange(path: str | Path = DEFAULT_CROSS_EXCHANGE_PATH) -> dict[str, Any]:
    source = Path(path)
    if not source.is_file():
        return {"available": False, "status": "WAITING", "symbols": [], "errors": {},
                "warnings": ["No cross-exchange snapshot has been collected."]}
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {"available": False, "status": "INVALID", "symbols": [], "errors": {},
                "warnings": ["Cross-exchange snapshot is unreadable or invalid."]}
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return {"available": False, "status": "INVALID", "symbols": [], "errors": {},
                "warnings": ["Unsupported cross-exchange snapshot schema."]}
    age = None
    generated_age = None
    try:
        stamp = datetime.fromisoformat(payload.get("generated_at"))
        if stamp.tzinfo is not None and stamp.utcoffset() is not None:
            generated_age = (datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds()
            age = max(0.0, generated_age)
    except (TypeError, ValueError, OverflowError):
        pass
    raw_symbols = payload.get("symbols")
    symbols = [item for item in raw_symbols if isinstance(item, dict)] if isinstance(raw_symbols, list) else []
    errors = payload.get("errors") if isinstance(payload.get("errors"), dict) else {}
    stale = age is None or age > MAX_AGE_SECONDS or (generated_age is not None and generated_age < -300)
    valid = [item for item in symbols if isinstance(item.get("venues"), list) and item.get("exchange_count", 0) > 0]
    warnings = []
    if stale:
        warnings.append("Cross-exchange data is stale, future-dated, or has no valid timezone-aware timestamp.")
    if errors:
        warnings.append("Some venue requests failed: " + ", ".join(sorted(errors)))
    for item in valid:
        dispersion = item.get("max_price_deviation_bps")
        if isinstance(dispersion, (int, float)) and dispersion > 15:
            warnings.append(f"{item.get('symbol')}: venue price dispersion exceeds 15 bps; check liquidity and timestamps.")
    status = "STALE" if stale else ("PARTIAL" if errors or len(valid) != len(symbols) or any(x.get("exchange_count", 0) < 3 for x in valid) else ("HEALTHY" if valid else "WAITING"))
    return {
        "available": bool(valid), "status": status, "generated_at": payload.get("generated_at"),
        "age_seconds": age, "freshness_threshold_seconds": MAX_AGE_SECONDS,
        "provider": payload.get("provider"), "mode": "read_only",
        "symbols": valid, "errors": errors, "warnings": warnings,
    }
