"""Read-only dashboard adapter for the explainable market regime engine."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.dashboard_data import read_market_candles
from app.dashboard_derivatives import DEFAULT_DERIVATIVES_PATH, read_derivatives_intelligence
from app.dashboard_cross_exchange import DEFAULT_CROSS_EXCHANGE_PATH, read_cross_exchange
from app.market.regime import analyze_market_regime


def read_market_regime(
    *,
    symbol: str,
    timeframe: str,
    database_path: str | Path,
    derivatives_path: str | Path = DEFAULT_DERIVATIVES_PATH,
    cross_exchange_path: str | Path = DEFAULT_CROSS_EXCHANGE_PATH,
) -> dict[str, Any]:
    market = read_market_candles(
        symbol=symbol, timeframe=timeframe, limit=150, database_path=database_path
    )
    derivatives_data = read_derivatives_intelligence(derivatives_path)
    cross_data = read_cross_exchange(cross_exchange_path)

    derivative_record = None
    derivative_status = derivatives_data.get("status", "UNKNOWN")
    if derivative_status in {"HEALTHY", "PARTIAL"}:
        for item in derivatives_data.get("records", []):
            snapshot = item.get("snapshot", {})
            if snapshot.get("symbol") == symbol.strip().upper():
                derivative_record = dict(snapshot)
                derivative_record["analysis"] = item.get("analysis", {})
                break

    cross_record = None
    cross_status = cross_data.get("status", "UNKNOWN")
    if cross_status in {"HEALTHY", "PARTIAL"}:
        for item in cross_data.get("symbols", []):
            if item.get("symbol") == symbol.strip().upper():
                cross_record = dict(item)
                cross_record["generated_at"] = cross_data.get("generated_at")
                break

    result = analyze_market_regime(
        market.get("candles", []),
        symbol=symbol.strip().upper(),
        timeframe=timeframe.strip().lower(),
        derivatives=derivative_record,
        cross_exchange=cross_record,
    )
    result["market_data_available"] = bool(market.get("available"))
    result["market_data_stale"] = bool(market.get("stale"))
    result["derivatives_source_status"] = derivative_status
    result["cross_exchange_source_status"] = cross_status
    warnings = list(result.get("warnings", []))
    if not market.get("available"):
        warnings.append("No locally stored candles are available for this symbol/timeframe.")
    if derivative_status == "STALE":
        warnings.append("Derivatives source is stale; derivatives context was excluded.")
    elif derivative_status in {"WAITING", "INVALID", "UNAVAILABLE"}:
        warnings.append(f"Derivatives source status is {derivative_status}; positioning is not assessed.")
    elif derivative_status == "PARTIAL" and derivative_record is None:
        warnings.append("Derivatives source is partial or has no matching symbol record.")
    if cross_status == "STALE":
        warnings.append("Cross-exchange source is stale; venue comparison was excluded.")
    elif cross_status in {"WAITING", "INVALID", "UNAVAILABLE"}:
        warnings.append(f"Cross-exchange source status is {cross_status}; venue comparison is unavailable.")
    elif cross_status == "PARTIAL" and cross_record is None:
        warnings.append("Cross-exchange source is partial or has no matching symbol record.")
    result["warnings"] = warnings
    return result
