"""Advisory portfolio readiness and correlation diagnostics.

This module evaluates research evidence only. It never authorizes or submits
paper/live orders and does not change the simulator's risk configuration.
"""
from __future__ import annotations

import math
from itertools import combinations
from typing import Any, Mapping

import numpy as np
import pandas as pd


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def build_correlation_risk(
    frames: Mapping[str, pd.DataFrame],
    *,
    windows: tuple[int, ...] = (30, 60),
    high_threshold: float = 0.80,
    moderate_threshold: float = 0.60,
) -> dict[str, Any]:
    """Compute causal trailing return correlations on timestamp intersections."""
    if not frames:
        return {"status": "UNAVAILABLE", "pairs": {}, "warnings": ["No symbol frames supplied."]}
    close_series: dict[str, pd.Series] = {}
    for symbol, frame in sorted(frames.items()):
        if not {"timestamp", "close"}.issubset(frame.columns):
            continue
        data = frame[["timestamp", "close"]].copy()
        data["timestamp"] = pd.to_datetime(data["timestamp"], utc=True, errors="coerce")
        data["close"] = pd.to_numeric(data["close"], errors="coerce")
        data = data.dropna().drop_duplicates("timestamp").sort_values("timestamp")
        data = data[data["close"] > 0]
        close_series[symbol] = data.set_index("timestamp")["close"]
    symbols = sorted(close_series)
    if len(symbols) < 2:
        return {"status": "UNAVAILABLE", "pairs": {}, "warnings": ["At least two valid symbol close series are required."]}
    aligned = pd.concat(close_series, axis=1, join="inner").dropna()
    returns = aligned.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    pairs: dict[str, dict[str, float | int | None]] = {}
    for a, b in combinations(symbols, 2):
        item: dict[str, float | int | None] = {"observations": int(len(returns))}
        for window in windows:
            if len(returns) < window:
                item[f"corr_{window}"] = None
                continue
            x = returns[a].tail(window).to_numpy(dtype=float)
            y = returns[b].tail(window).to_numpy(dtype=float)
            corr = float(np.corrcoef(x, y)[0, 1]) if np.std(x) > 0 and np.std(y) > 0 else None
            item[f"corr_{window}"] = round(corr, 4) if corr is not None and math.isfinite(corr) else None
        pairs[f"{a}-{b}"] = item
    primary_window = max(windows)
    available = [
        (key, value.get(f"corr_{primary_window}"))
        for key, value in pairs.items()
        if value.get(f"corr_{primary_window}") is not None
    ]
    if not available:
        return {"status": "INSUFFICIENT_DATA", "windows": list(windows), "primary_window": primary_window,
                "observations": int(len(returns)), "pairs": pairs,
                "warnings": [f"Fewer than {primary_window} synchronized return observations."]}
    key, value = max(available, key=lambda row: abs(float(row[1])))
    absolute = abs(float(value))
    level = "HIGH" if absolute >= high_threshold else "MODERATE" if absolute >= moderate_threshold else "LOW"
    return {
        "status": "HEALTHY", "windows": list(windows), "primary_window": primary_window,
        "observations": int(len(returns)), "pairs": pairs,
        "highest_absolute_pair": key, "highest_absolute_correlation": round(absolute, 4),
        "concentration_level": level,
        "interpretation": "High pairwise correlation reduces diversification; it is a concentration warning, not a directional forecast.",
        "advisory_only": True,
    }


def evaluate_portfolio_readiness(
    payload: Mapping[str, Any],
    *,
    min_trades: int = 30,
    min_positive_folds: int = 2,
    max_drawdown_pct: float = 10.0,
    min_profit_factor: float = 1.05,
) -> dict[str, Any]:
    """Apply conservative evidence gates; never grants execution authority."""
    metrics = payload.get("metrics") or {}
    wf = payload.get("walk_forward") or {}
    stress = payload.get("stress_scenarios") or {}
    quality = payload.get("data_quality") or {}
    funding = payload.get("funding_quality") or {}
    trades = int(metrics.get("total_trades") or 0)
    ret = _finite(metrics.get("total_return_pct"))
    dd = _finite(metrics.get("max_drawdown_pct"))
    pf = _finite(metrics.get("profit_factor"))
    median_oos = _finite(wf.get("median_oos_return_pct"))
    positive_folds = int(wf.get("positive_return_folds") or 0)
    fold_count = len(wf.get("folds") or [])
    double_cost_return = _finite((stress.get("double_costs") or {}).get("total_return_pct"))
    all_data_good = bool(quality) and all(
        isinstance(row, Mapping) and row.get("data_quality") == "GOOD"
        for row in quality.values()
    )
    funding_healthy = funding.get("status") == "HEALTHY"
    checks = {
        "complete_market_data": all_data_good,
        "complete_funding_history": funding_healthy,
        "positive_full_sample_return": ret is not None and ret > 0,
        "positive_median_walk_forward_return": median_oos is not None and median_oos > 0,
        "walk_forward_fold_consistency": fold_count >= 2 and positive_folds >= min_positive_folds,
        "drawdown_within_configured_limit": dd is not None and dd <= max_drawdown_pct,
        "profit_factor_above_minimum": pf is not None and pf >= min_profit_factor,
        "survives_double_cost_stress": double_cost_return is not None and double_cost_return > 0,
        "minimum_trade_sample": trades >= min_trades,
    }
    failed = [name for name, passed in checks.items() if not passed]
    ready = not failed
    return {
        "status": "READY_FOR_PAPER_REVIEW" if ready else "NOT_READY",
        "passed_checks": sum(bool(v) for v in checks.values()),
        "total_checks": len(checks),
        "checks": checks,
        "blocking_reasons": failed,
        "thresholds": {
            "min_trades": min_trades,
            "min_positive_folds": min_positive_folds,
            "max_drawdown_pct": max_drawdown_pct,
            "min_profit_factor": min_profit_factor,
            "double_cost_return_min_pct": 0.0,
        },
        "paper_review_only": True,
        "live_trading_authorized": False,
        "execution_enabled": False,
        "note": "Passing this gate permits human review for a paper-only trial; it is not evidence of future profitability and never enables execution.",
    }


def assess_signal_quality_advisory(
    *,
    confidence: float | None = None,
    volatility_regime: str | None = None,
    volume_ratio: float | None = None,
    expected_gross_return_pct: float | None = None,
    round_trip_cost_pct: float = 0.30,
    high_volume_exhaustion_threshold: float = 1.48,
    thin_volume_threshold: float = 0.67,
    low_confidence_threshold: float = 0.70,
) -> dict[str, Any]:
    """Emit strictly advisory-only signal-quality risk warnings from Phase C diagnostics.

    Never issues trade instructions, modifies strategy thresholds, or enables execution.
    """
    cost = _finite(round_trip_cost_pct)
    if cost is None or cost < 0.0:
        raise ValueError("round_trip_cost_pct must be finite and >= 0")

    warning_codes: list[str] = []
    warnings: list[str] = []

    vol_norm = str(volatility_regime or "").strip().upper()
    if vol_norm == "HIGH":
        warning_codes.append("HIGH_VOL_WHIPSAW")
        warnings.append(
            "HIGH volatility regime detected: Phase C discovery diagnostics showed negative gross expectancy (-0.15%) and elevated whipsaw risk."
        )

    vr = _finite(volume_ratio)
    if vr is not None:
        if vr > high_volume_exhaustion_threshold:
            warning_codes.append("VOLUME_EXHAUSTION")
            warnings.append(
                f"Volume spike exhaustion (volume_ratio={vr:.2f}x > {high_volume_exhaustion_threshold:.2f}x): Phase C Q4 volume spikes showed 41.6% gross win rate and negative gross drift."
            )
        elif vr < thin_volume_threshold:
            warning_codes.append("THIN_VOLUME")
            warnings.append(
                f"Thin volume activity (volume_ratio={vr:.2f}x < {thin_volume_threshold:.2f}x): Phase C Q1 volume showed negative gross drift and higher execution-slippage risk."
            )

    conf = _finite(confidence)
    if conf is not None and conf < low_confidence_threshold:
        warning_codes.append("LOW_CONFIDENCE")
        warnings.append(
            f"Low signal consensus (confidence={conf:.2f} < {low_confidence_threshold:.2f}): Phase C 0.60-0.69 bucket showed negative gross expectancy (-0.15%)."
        )

    gross = _finite(expected_gross_return_pct)
    if gross is not None and gross <= cost:
        warning_codes.append("COST_HURDLE_GAP")
        warnings.append(
            f"Expected gross drift ({gross:.4f}%) does not clear assumed round-trip cost hurdle ({cost:.4f}%)."
        )

    if len(warning_codes) >= 2 or "HIGH_VOL_WHIPSAW" in warning_codes or "COST_HURDLE_GAP" in warning_codes:
        quality_tier = "ELEVATED_RISK"
    elif warning_codes:
        quality_tier = "CAUTION"
    else:
        quality_tier = "BASELINE_UNVALIDATED"

    return {
        "quality_tier": quality_tier,
        "risk_warning_codes": warning_codes,
        "warning_count": len(warning_codes),
        "warnings": warnings,
        "thresholds": {
            "round_trip_cost_pct": cost,
            "high_volume_exhaustion_threshold": high_volume_exhaustion_threshold,
            "thin_volume_threshold": thin_volume_threshold,
            "low_confidence_threshold": low_confidence_threshold,
        },
        "advisory_only": True,
        "trade_instruction": None,
        "live_trading_authorized": False,
        "execution_enabled": False,
    }


def evaluate_promotion_criteria(
    *,
    oos_events: int,
    mean_gross_return_pct: float | None,
    mean_net_return_pct: float | None,
    round_trip_cost_pct: float = 0.30,
    ci95_low_pct: float | None = None,
    holm_p_value: float | None = None,
    positive_folds: int = 0,
    total_folds: int = 0,
    execution_friction_positive_scenarios: int = 0,
    funding_covers_full_sample: bool = False,
    min_oos_events: int = 100,
) -> dict[str, Any]:
    """Explicit advisory-only promotion criteria gate; never authorizes live execution."""
    gross = _finite(mean_gross_return_pct)
    net = _finite(mean_net_return_pct)
    ci_low = _finite(ci95_low_pct)
    holm_p = _finite(holm_p_value)
    cost = _finite(round_trip_cost_pct)
    if cost is None or cost < 0.0:
        raise ValueError("round_trip_cost_pct must be finite and >= 0")

    checks = {
        "minimum_non_overlapping_oos_sample": int(oos_events) >= min_oos_events,
        "gross_edge_clears_cost_hurdle": gross is not None and gross > cost,
        "positive_oos_net_expectancy": net is not None and net > 0.0,
        "bootstrap_ci95_strictly_positive": ci_low is not None and ci_low > 0.0,
        "holm_multiple_testing_significant": holm_p is not None and holm_p < 0.05,
        "multi_fold_oos_consistency": total_folds >= 2 and positive_folds == total_folds,
        "survives_execution_friction_sensitivity": int(execution_friction_positive_scenarios) > 0,
        "complete_funding_coverage_for_full_sample": bool(funding_covers_full_sample),
    }
    blocking = [name for name, ok in checks.items() if not ok]
    return {
        "status": "READY_FOR_HUMAN_PAPER_REVIEW" if not blocking else "NOT_READY_FOR_PROMOTION",
        "passed_checks": sum(bool(v) for v in checks.values()),
        "total_checks": len(checks),
        "checks": checks,
        "blocking_reasons": blocking,
        "paper_review_only": True,
        "advisory_only": True,
        "live_trading_authorized": False,
        "execution_enabled": False,
        "note": "Advisory evidence gate only. Passing permits human review for a paper-only trial and never enables live execution.",
    }
