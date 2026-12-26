"""Explainable, read-only market regime classification from OHLCV and derivatives context.

This module emits market context only. It never creates signals, orders, or risk changes.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from statistics import median
from typing import Any


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _timestamp_age(value: Any, now: datetime | None = None) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            return None
        current = now or datetime.now(timezone.utc)
        age = (current - stamp.astimezone(timezone.utc)).total_seconds()
        return max(0.0, age) if age >= -300 else None
    except (ValueError, OverflowError):
        return None


def _timeframe_seconds(timeframe: str) -> int | None:
    if not isinstance(timeframe, str) or len(timeframe) < 2:
        return None
    unit, raw = timeframe[-1], timeframe[:-1]
    if not raw.isdigit() or int(raw) <= 0:
        return None
    return int(raw) * {"m": 60, "h": 3600, "d": 86400}.get(unit, 0) or None


def analyze_market_regime(
    candles: list[dict[str, Any]],
    *,
    symbol: str,
    timeframe: str,
    derivatives: dict[str, Any] | None = None,
    cross_exchange: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Classify trend, volatility, activity/liquidity and positioning independently."""
    warnings: list[str] = []
    reasons: list[str] = []
    valid: list[dict[str, float | str]] = []
    for row in candles if isinstance(candles, list) else []:
        if not isinstance(row, dict):
            continue
        values = {key: _finite(row.get(key)) for key in ("open", "high", "low", "close", "volume")}
        stamp = row.get("timestamp")
        if any(values[key] is None for key in values) or not isinstance(stamp, str):
            continue
        o, h, low, close, volume = (values[key] for key in ("open", "high", "low", "close", "volume"))
        if close <= 0 or low <= 0 or h < low or h < max(o, close) or low > min(o, close) or volume < 0:
            continue
        valid.append({"open": o, "high": h, "low": low, "close": close, "volume": volume, "timestamp": stamp})
    valid.sort(key=lambda item: str(item["timestamp"]))
    if len(valid) < 60:
        return {
            "available": False, "status": "INSUFFICIENT_DATA", "symbol": symbol,
            "timeframe": timeframe, "candle_count": len(valid), "minimum_candles": 60,
            "trend": "UNKNOWN", "volatility": "UNKNOWN", "liquidity": "UNKNOWN",
            "positioning": "UNKNOWN", "liquidation_risk": "NOT_ASSESSED",
            "confidence": 0.0, "reasons": ["At least 60 valid candles are required."],
            "warnings": ["No regime conclusion is produced from a short sample."],
            "mode": "read_only", "advisory_only": True, "trade_instruction": None,
        }

    closes = [float(row["close"]) for row in valid]
    highs = [float(row["high"]) for row in valid]
    lows = [float(row["low"]) for row in valid]
    volumes = [float(row["volume"]) for row in valid]
    last = valid[-1]
    close = closes[-1]
    sma20 = sum(closes[-20:]) / 20
    sma50 = sum(closes[-50:]) / 50
    return20 = (close / closes[-21] - 1.0) * 100.0
    slope20 = (closes[-1] / closes[-20] - 1.0) * 100.0
    sma_gap = (sma20 / sma50 - 1.0) * 100.0
    trend = "SIDEWAYS"
    trend_score = min(1.0, abs(return20) / 5.0)
    if return20 >= 1.5 and slope20 > 0 and close > sma20 and sma20 >= sma50:
        trend = "BULLISH"
        reasons.append("20-candle return and short-term slope are positive; price is above SMA20 and SMA20 is not below SMA50.")
    elif return20 <= -1.5 and slope20 < 0 and close < sma20 and sma20 <= sma50:
        trend = "BEARISH"
        reasons.append("20-candle return and short-term slope are negative; price is below SMA20 and SMA20 is not above SMA50.")
    elif abs(return20) < 1.5 and abs(sma_gap) < 1.0:
        reasons.append("20-candle return and SMA20/SMA50 separation are both contained; range conditions are more plausible.")
    else:
        trend = "MIXED"
        reasons.append("Trend filters disagree or do not clear the directional thresholds.")

    true_ranges = []
    for i in range(1, len(valid)):
        true_ranges.append(max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1])))
    atr14 = sum(true_ranges[-14:]) / 14
    atr_pct = atr14 / close * 100.0
    range_pct = [(highs[i] - lows[i]) / closes[i] * 100.0 for i in range(1, len(valid))]
    recent_range = median(range_pct[-14:])
    baseline_range = median(range_pct[-60:-14]) if len(range_pct) >= 60 else median(range_pct[:-14])
    vol_ratio = recent_range / baseline_range if baseline_range > 0 else None
    volatility = "NORMAL"
    if vol_ratio is not None and vol_ratio >= 1.7:
        volatility = "HIGH"
        reasons.append(f"Recent median candle range is {vol_ratio:.2f}x its prior baseline.")
    elif vol_ratio is not None and vol_ratio <= 0.65:
        volatility = "LOW"
        reasons.append(f"Recent median candle range is {vol_ratio:.2f}x its prior baseline.")
    else:
        reasons.append("Recent candle range is near its historical baseline.")

    recent_volume = median(volumes[-5:])
    baseline_volume = median(volumes[-25:-5])
    volume_ratio = recent_volume / baseline_volume if baseline_volume > 0 else None
    liquidity = "UNKNOWN"
    if volume_ratio is not None:
        liquidity = "THIN_ACTIVITY" if volume_ratio < 0.4 else "NORMAL_ACTIVITY"
        if liquidity == "THIN_ACTIVITY":
            reasons.append(f"Recent median candle volume is only {volume_ratio:.2f}x the preceding 20-candle baseline.")
    else:
        warnings.append("Volume baseline is unavailable; liquidity cannot be inferred from OHLCV.")

    positioning = "UNKNOWN"
    liquidation_risk = "NOT_ASSESSED"
    derivatives_age = None
    if isinstance(derivatives, dict):
        derivatives_age = _timestamp_age(derivatives.get("stats_timestamp") or derivatives.get("observed_at"), now)
        if derivatives_age is None or derivatives_age > 900:
            warnings.append("Derivatives snapshot is stale or has no valid timestamp; positioning is not used.")
        else:
            funding = _finite(derivatives.get("funding_rate"))
            account_ratio = _finite(derivatives.get("account_long_short_ratio"))
            oi_change = _finite((derivatives.get("analysis") or {}).get("open_interest_change_pct")) if isinstance(derivatives.get("analysis"), dict) else None
            if funding is not None and account_ratio is not None:
                if funding >= 0.0005 and account_ratio >= 1.5 and oi_change is not None and oi_change >= 1.0:
                    positioning = "CROWDED_LONG"
                    reasons.append("Positive funding and elevated long/short account ratio indicate potentially crowded long positioning.")
                elif funding <= -0.0005 and account_ratio <= (1 / 1.5) and oi_change is not None and oi_change >= 1.0:
                    positioning = "CROWDED_SHORT"
                    reasons.append("Negative funding and low long/short account ratio indicate potentially crowded short positioning.")
                else:
                    positioning = "NO_EXTREME_DETECTED"
            else:
                warnings.append("Funding or account long/short ratio is missing; positioning remains unknown.")
            if oi_change is None:
                if positioning == "NO_EXTREME_DETECTED":
                    positioning = "INSUFFICIENT_CONFIRMATION"
                warnings.append("Open-interest change is unavailable; crowding labels require at least 1% OI growth confirmation.")
            long_liq = _finite(derivatives.get("long_liquidations_usd"))
            short_liq = _finite(derivatives.get("short_liquidations_usd"))
            if long_liq is not None and short_liq is not None and max(long_liq, short_liq) > 0:
                if volatility == "HIGH" and volume_ratio is not None and volume_ratio >= 1.5:
                    liquidation_risk = "ELEVATED_ACTIVITY"
                    reasons.append("Reported liquidation activity coincides with elevated candle-range volatility and volume; cascade is not confirmed.")
                else:
                    liquidation_risk = "LIQUIDATIONS_REPORTED"
            else:
                liquidation_risk = "NO_RELIABLE_PRINTS"
                warnings.append("No positive liquidation prints are present; a liquidation cascade cannot be inferred from funding or open interest alone.")

    cross_age = None
    dispersion = None
    if isinstance(cross_exchange, dict):
        cross_age = _timestamp_age(cross_exchange.get("generated_at"), now)
        if cross_age is None or cross_age > 300:
            warnings.append("Cross-exchange snapshot is stale; venue dispersion is excluded.")
        else:
            dispersion = _finite(cross_exchange.get("max_price_deviation_bps"))
            if dispersion is not None and dispersion > 15:
                warnings.append("Cross-venue price dispersion exceeds 15 bps; check asynchronous quotes and venue liquidity.")

    latest_age = _timestamp_age(str(last["timestamp"]), now)
    interval_seconds = _timeframe_seconds(timeframe)
    freshness_limit = max(300, interval_seconds * 3) if interval_seconds else 300
    if latest_age is None or latest_age > freshness_limit:
        warnings.append("Latest candle is stale or its timestamp is invalid; confidence is reduced.")
    if len(valid) < len(candles):
        warnings.append(f"{len(candles) - len(valid)} malformed candle rows were excluded.")

    quality_penalty = 0.0
    if latest_age is None or latest_age > freshness_limit:
        quality_penalty += 0.25
    if warnings and any("Derivatives snapshot is stale" in item or "Cross-exchange snapshot is stale" in item for item in warnings):
        quality_penalty += 0.1
    confidence = max(0.0, min(1.0, 0.45 + 0.35 * trend_score + 0.1 * (len(valid) >= 100) - quality_penalty))
    return {
        "available": True, "status": "STALE" if latest_age is None or latest_age > freshness_limit else "HEALTHY",
        "symbol": symbol, "timeframe": timeframe, "candle_count": len(valid),
        "latest_candle_at": last["timestamp"], "latest_candle_age_seconds": latest_age,
        "freshness_threshold_seconds": freshness_limit,
        "trend": trend, "volatility": volatility, "liquidity": liquidity,
        "positioning": positioning, "liquidation_risk": liquidation_risk,
        "confidence": round(confidence, 3),
        "metrics": {
            "return_20_pct": round(return20, 4), "slope_20_pct": round(slope20, 4),
            "sma20": round(sma20, 8), "sma50": round(sma50, 8),
            "sma_gap_pct": round(sma_gap, 4), "atr14_pct": round(atr_pct, 4),
            "recent_vs_baseline_range": round(vol_ratio, 3) if vol_ratio is not None else None,
            "recent_vs_baseline_volume": round(volume_ratio, 3) if volume_ratio is not None else None,
            "cross_exchange_dispersion_bps": round(dispersion, 3) if dispersion is not None else None,
        },
        "reasons": reasons, "warnings": warnings, "mode": "read_only",
        "advisory_only": True, "trade_instruction": None,
    }
