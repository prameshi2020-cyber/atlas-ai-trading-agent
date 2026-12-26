"""Atomic persistence for the latest market collection diagnostic snapshot."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MARKET_STATUS_PATH = PROJECT_ROOT / "data" / "market_status" / "latest.json"


def write_market_status(
    report: Any,
    path: str | Path = DEFAULT_MARKET_STATUS_PATH,
) -> Path:
    """Atomically persist a JSON-safe market report; never touches trading state."""
    to_dict = getattr(report, "to_dict", None)
    if not callable(to_dict):
        raise TypeError("report must provide to_dict()")

    payload = to_dict()
    if not isinstance(payload, dict):
        raise TypeError("report.to_dict() must return a dictionary")

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)

    try:
        temporary.write_text(serialized + "\n", encoding="utf-8")
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass

    return destination


def read_market_status(
    path: str | Path = DEFAULT_MARKET_STATUS_PATH,
) -> dict[str, Any] | None:
    """Read the latest snapshot. Missing or invalid snapshots return None."""
    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None

    return payload if isinstance(payload, dict) else None
