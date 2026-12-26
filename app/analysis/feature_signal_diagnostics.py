"""Read-only Phase C feature & signal diagnostic study; advisory research only."""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.atr_sensitivity import _build_features
from app.analysis.bootstrap_validation import _bootstrap_group_means, holm_adjust
from app.analysis.feed_regime_backtest import DEFAULT_DB, DEFAULT_SYMBOLS, load_closed_feed_candles
from app.analysis.strategy import StrategyEngine

DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "reports" / "research"
WARMUP_BARS = 168
FOLDS = 5
DISCOVERY_FOLDS = (0, 1, 2)
HOLDOUT_FOLDS = (3, 4)
REQUIRED_COLS = (
    "ema_9", "ema_21", "sma_50", "rsi_14", "macd_histogram",
    "atr_14", "price_vs_ema21", "price_vs_sma50", "momentum_10", "momentum_20",
)


def _trend_regime(candles: pd.DataFrame, index: int) -> str:
    """Causal trend classifier matching signal_forward_returns and app/market/regime.py."""
    if index < 59:
        return "UNKNOWN"
    x = candles["close"].iloc[index - 59:index + 1].to_numpy(dtype=float)
    close, sma20, sma50 = float(x[-1]), float(np.mean(x[-20:])), float(np.mean(x[-50:]))
    r20 = (close / float(x[-21]) - 1.0) * 100.0
    slope = (close / float(x[-20]) - 1.0) * 100.0
    if r20 >= 1.5 and slope > 0 and close > sma20 and sma20 >= sma50:
        return "BULLISH"
    if r20 <= -1.5 and slope < 0 and close < sma20 and sma20 <= sma50:
        return "BEARISH"
    if abs(r20) < 1.5 and abs(sma20 / sma50 - 1.0) < 0.01:
        return "SIDEWAYS"
    return "MIXED"


def _volatility_regime(candles: pd.DataFrame, index: int) -> str:
    """Causal volatility classifier matching app/market/regime.py (14-bar vs 46-bar median range)."""
    if index < 59:
        return "UNKNOWN"
    window = candles.iloc[index - 59:index + 1]
    highs = window["high"].to_numpy(dtype=float)
    lows = window["low"].to_numpy(dtype=float)
    closes = window["close"].to_numpy(dtype=float)
    range_pct = (highs[1:] - lows[1:]) / np.where(closes[1:] > 0, closes[1:], np.nan) * 100.0
    if not np.all(np.isfinite(range_pct)):
        return "UNKNOWN"
    recent = float(median(range_pct[-14:]))
    baseline = float(median(range_pct[:-14]))
    if baseline <= 0:
        return "UNKNOWN"
    ratio = recent / baseline
    if ratio >= 1.7:
        return "HIGH"
    if ratio <= 0.65:
        return "LOW"
    return "NORMAL"


def _rsi_zone(rsi: float) -> str:
    if rsi < 30.0:
        return "<30 (oversold)"
    if rsi < 50.0:
        return "30-50 (weak)"
    if rsi <= 70.0:
        return "50-70 (bullish)"
    return ">70 (overbought)"


def _confidence_bucket(conf: float) -> str:
    if conf < 0.70:
        return "0.60-0.69"
    if conf < 0.80:
        return "0.70-0.79"
    if conf < 0.90:
        return "0.80-0.89"
    return "0.90-1.00"


def _price_forward(candles: pd.DataFrame, decision_index: int, horizon: int,
                   side: str, fee_pct: float, slippage_pct: float) -> dict[str, float] | None:
    entry_index = decision_index + 1
    exit_index = decision_index + horizon
    if entry_index < 0 or exit_index < entry_index or exit_index >= len(candles):
        return None
    op = float(candles.iloc[entry_index]["open"])
    cl = float(candles.iloc[exit_index]["close"])
    if not (math.isfinite(op) and math.isfinite(cl) and op > 0 and cl > 0):
        return None
    fee, slip = fee_pct / 100.0, slippage_pct / 100.0
    if side == "BUY":
        en, ex = op * (1.0 + slip), cl * (1.0 - slip)
        gross = (cl / op - 1.0) * 100.0
        net = (ex / en - 1.0 - fee * (1.0 + ex / en)) * 100.0
    else:
        en, ex = op * (1.0 - slip), cl * (1.0 + slip)
        gross = ((op - cl) / op) * 100.0
        net = ((en - ex) / en - fee * (1.0 + ex / en)) * 100.0
    return {
        "gross_return_pct": float(gross),
        "net_return_pct": float(net),
        "cost_drag_pct": float(gross - net),
        "entry_index": int(entry_index),
        "exit_index": int(exit_index),
    }


def _non_overlapping(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[int, str, str], list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        groups[(int(event["oos_fold"]), event["symbol"], event["side"])].append(event)
    selected: list[dict[str, Any]] = []
    for rows in groups.values():
        last_exit = -1
        for event in sorted(rows, key=lambda x: x["decision_index"]):
            if event["decision_index"] > last_exit:
                selected.append(event)
                last_exit = event["exit_index"]
    return selected


def _metrics(events: list[dict[str, Any]]) -> dict[str, Any]:
    if not events:
        return {
            "events": 0, "mean_gross_return_pct": None, "mean_net_return_pct": None,
            "median_net_return_pct": None, "mean_cost_drag_pct": None,
            "gross_win_rate_pct": None, "net_win_rate_pct": None, "profit_factor": None,
        }
    gross = np.asarray([e["gross_return_pct"] for e in events], dtype=float)
    net = np.asarray([e["net_return_pct"] for e in events], dtype=float)
    drag = np.asarray([e["cost_drag_pct"] for e in events], dtype=float)
    wins, losses = net[net > 0], net[net < 0]
    pf = round(float(wins.sum() / abs(losses.sum())), 4) if len(losses) and abs(losses.sum()) > 0 else None
    return {
        "events": int(len(events)),
        "mean_gross_return_pct": round(float(gross.mean()), 4),
        "mean_net_return_pct": round(float(net.mean()), 4),
        "median_net_return_pct": round(float(np.median(net)), 4),
        "mean_cost_drag_pct": round(float(drag.mean()), 4),
        "gross_win_rate_pct": round(float(np.mean(gross > 0) * 100.0), 2),
        "net_win_rate_pct": round(float(np.mean(net > 0) * 100.0), 2),
        "profit_factor": pf,
    }


def _summarize_distribution(values: list[float]) -> dict[str, Any]:
    arr = np.asarray([v for v in values if v is not None and math.isfinite(v)], dtype=float)
    if len(arr) == 0:
        return {"n": 0, "mean": None, "median": None, "p10": None, "p90": None}
    return {
        "n": int(len(arr)),
        "mean": round(float(arr.mean()), 4),
        "median": round(float(np.median(arr)), 4),
        "p10": round(float(np.quantile(arr, 0.10)), 4),
        "p90": round(float(np.quantile(arr, 0.90)), 4),
    }


def _group_metrics(events: list[dict[str, Any]], key_fn) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        groups[str(key_fn(event))].append(event)
    return {k: _metrics(v) for k, v in sorted(groups.items())}


def _quartile_breakdown(events: list[dict[str, Any]], feature: str) -> dict[str, Any]:
    vals = [float(e[feature]) for e in events if e.get(feature) is not None and math.isfinite(e[feature])]
    if len(vals) < 8:
        return {"cutoffs": [], "buckets": {}}
    q25, q50, q75 = [float(x) for x in np.quantile(vals, [0.25, 0.50, 0.75])]
    def bucket(e: dict[str, Any]) -> str:
        v = e.get(feature)
        if v is None or not math.isfinite(v):
            return "MISSING"
        if v <= q25:
            return f"Q1 (<={q25:.3f})"
        if v <= q50:
            return f"Q2 ({q25:.3f}..{q50:.3f})"
        if v <= q75:
            return f"Q3 ({q50:.3f}..{q75:.3f})"
        return f"Q4 (>{q75:.3f})"
    return {
        "cutoffs": [round(q25, 4), round(q50, 4), round(q75, 4)],
        "buckets": _group_metrics(events, bucket),
    }


def run_feature_diagnostics(
    *,
    db_path: str | Path = DEFAULT_DB,
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS,
    timeframe: str = "1h",
    horizon: int = 12,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    bootstrap_reps: int = 500,
    seed: int = 20261224,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run causal feature & signal diagnostics with discovery/holdout split."""
    if not symbols or horizon < 1:
        raise ValueError("symbols and positive horizon are required")
    if not (0.0 <= fee_pct < 100.0 and 0.0 <= slippage_pct < 100.0):
        raise ValueError("invalid cost assumptions")

    generated = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    pair_status: list[dict[str, Any]] = []
    all_events: list[dict[str, Any]] = []
    dist_buckets: dict[str, dict[str, list[float]]] = {
        act: defaultdict(list) for act in ("BUY", "SELL", "HOLD")
    }
    dist_features = (
        "rsi_14", "ema_spread_pct", "macd_hist_pct", "price_vs_ema21",
        "price_vs_sma50", "momentum_10", "momentum_20", "atr_pct",
        "volatility_20", "volume_ratio", "bb_position",
    )

    for raw_symbol in symbols:
        symbol = str(raw_symbol).upper()
        candles, quality = load_closed_feed_candles(db_path, symbol, timeframe, now=generated)
        if len(candles) < WARMUP_BARS + horizon + 60:
            pair_status.append({"symbol": symbol, "status": "INSUFFICIENT_DATA", "quality": quality})
            continue
        features = _build_features(candles, fast_period=9, slow_period=21, atr_period=14)
        engine = StrategyEngine()
        fold_size = max(1, (len(candles) - WARMUP_BARS) // FOLDS)

        for index in range(WARMUP_BARS, len(candles) - horizon):
            row = features.iloc[index]
            if row[list(REQUIRED_COLS)].isna().any():
                continue
            fold = min(FOLDS - 1, (index - WARMUP_BARS) // fold_size)
            fold_start = WARMUP_BARS + fold * fold_size
            fold_end = len(candles) if fold == FOLDS - 1 else min(len(candles), fold_start + fold_size)
            if index + horizon >= fold_end:
                continue

            sig = engine.generate_signal(symbol=symbol, features=features.iloc[index:index + 1])
            close_px = float(row["close"])
            ema21 = float(row["ema_21"])
            feat_vals = {
                "rsi_14": float(row["rsi_14"]),
                "ema_spread_pct": float((row["ema_9"] - ema21) / ema21 * 100.0) if ema21 > 0 else np.nan,
                "macd_hist_pct": float(row["macd_histogram"] / close_px * 100.0) if close_px > 0 else np.nan,
                "price_vs_ema21": float(row["price_vs_ema21"]),
                "abs_price_vs_ema21": abs(float(row["price_vs_ema21"])),
                "price_vs_sma50": float(row["price_vs_sma50"]),
                "momentum_10": float(row["momentum_10"]),
                "abs_momentum_10": abs(float(row["momentum_10"])),
                "momentum_20": float(row["momentum_20"]),
                "atr_pct": float(row["atr_14"] / close_px * 100.0) if close_px > 0 else np.nan,
                "volatility_20": float(row["volatility_20"]) if pd.notna(row["volatility_20"]) else np.nan,
                "volume_ratio": float(row["volume_ratio"]) if pd.notna(row["volume_ratio"]) else np.nan,
                "bb_position": float(row["bb_position"]) if pd.notna(row["bb_position"]) else np.nan,
            }

            if fold in DISCOVERY_FOLDS:
                for fname in dist_features:
                    v = feat_vals[fname]
                    if math.isfinite(v):
                        dist_buckets[sig.action][fname].append(v)

            if sig.action not in ("BUY", "SELL"):
                continue
            priced = _price_forward(candles, index, horizon, sig.action, fee_pct, slippage_pct)
            if priced is None:
                continue
            trend = _trend_regime(candles, index)
            vol_reg = _volatility_regime(candles, index)
            all_events.append({
                "symbol": symbol,
                "side": sig.action,
                "score": float(sig.score),
                "confidence": float(sig.confidence),
                "confidence_bucket": _confidence_bucket(float(sig.confidence)),
                "rsi_zone": _rsi_zone(feat_vals["rsi_14"]),
                "trend_regime": trend,
                "volatility_regime": vol_reg,
                "decision_index": int(index),
                "oos_fold": int(fold),
                "decision_at": candles.iloc[index]["timestamp"].isoformat(),
                "fold_start": candles.iloc[fold_start]["timestamp"].isoformat(),
                "fold_end": candles.iloc[fold_end - 1]["timestamp"].isoformat(),
                **priced,
                **feat_vals,
            })
        pair_status.append({"symbol": symbol, "status": "COMPLETE", "quality": quality})

    discovery_raw = [e for e in all_events if e["oos_fold"] in DISCOVERY_FOLDS]
    holdout_raw = [e for e in all_events if e["oos_fold"] in HOLDOUT_FOLDS]
    discovery_non = _non_overlapping(discovery_raw)
    holdout_non = _non_overlapping(holdout_raw)

    # Fit threshold cutoffs STRICTLY on discovery non-overlapping events.
    disc_atr = [e["atr_pct"] for e in discovery_non if math.isfinite(e["atr_pct"])]
    disc_pve = [e["abs_price_vs_ema21"] for e in discovery_non if math.isfinite(e["abs_price_vs_ema21"])]
    q50_atr = float(np.quantile(disc_atr, 0.50)) if disc_atr else 0.0
    q75_abs_pve21 = float(np.quantile(disc_pve, 0.75)) if disc_pve else float("inf")

    hypotheses = [
        ("H1_trend_aligned", "BUY only in BULLISH, SELL only in BEARISH (causal trend gate)",
         lambda e: (e["side"] == "BUY" and e["trend_regime"] == "BULLISH") or (e["side"] == "SELL" and e["trend_regime"] == "BEARISH")),
        ("H2_avoid_rsi_overextended", "Exclude BUY when RSI>70 and SELL when RSI<30",
         lambda e: not ((e["side"] == "BUY" and e["rsi_14"] > 70.0) or (e["side"] == "SELL" and e["rsi_14"] < 30.0))),
        ("H3_above_median_atr_pct", f"Require ATR% >= discovery median ({q50_atr:.3f}%)",
         lambda e: math.isfinite(e["atr_pct"]) and e["atr_pct"] >= q50_atr),
        ("H4_avoid_high_vol_regime", "Exclude HIGH volatility regime (14-bar range >= 1.7x baseline)",
         lambda e: e["volatility_regime"] != "HIGH"),
        ("H5_high_confidence_only", "Require |score| >= 0.80 (stronger multi-indicator consensus)",
         lambda e: e["confidence"] >= 0.80),
        ("H6_avoid_stretched_ema21", f"Require |price_vs_ema21| <= discovery Q75 ({q75_abs_pve21:.3f}%)",
         lambda e: math.isfinite(e["abs_price_vs_ema21"]) and e["abs_price_vs_ema21"] <= q75_abs_pve21),
        ("H7_volume_confirmed", "Require volume_ratio >= 1.0 (above 20-bar average volume)",
         lambda e: math.isfinite(e["volume_ratio"]) and e["volume_ratio"] >= 1.0),
        ("H8_avoid_sideways", "Exclude SIDEWAYS trend regime",
         lambda e: e["trend_regime"] != "SIDEWAYS"),
    ]

    holdout_baseline_metrics = _metrics(holdout_non)
    holdout_baseline_bs = _bootstrap_group_means(
        holdout_raw, lambda _e: "BASELINE", reps=bootstrap_reps, block_hours=168, seed=seed,
    ).get("BASELINE", {})
    baseline_holdout_mean = holdout_baseline_metrics["mean_net_return_pct"]

    candidate_rows: list[dict[str, Any]] = []
    for idx, (hid, desc, pred) in enumerate(hypotheses, start=1):
        d_sub = [e for e in discovery_raw if pred(e)]
        h_sub = [e for e in holdout_raw if pred(e)]
        d_non = _non_overlapping(d_sub)
        h_non = _non_overlapping(h_sub)
        d_m = _metrics(d_non)
        h_m = _metrics(h_non)
        bs = _bootstrap_group_means(
            h_sub, lambda _e: hid, reps=bootstrap_reps, block_hours=168, seed=seed + idx * 100,
        ).get(hid, {})
        fold_means = []
        for f in HOLDOUT_FOLDS:
            f_rows = [e for e in h_non if e["oos_fold"] == f]
            if f_rows:
                fold_means.append(float(np.mean([e["net_return_pct"] for e in f_rows])))
        pos_folds = sum(1 for x in fold_means if x > 0)
        folds_with = len(fold_means)
        delta_vs_base = (
            round(h_m["mean_net_return_pct"] - baseline_holdout_mean, 4)
            if h_m["mean_net_return_pct"] is not None and baseline_holdout_mean is not None
            else None
        )
        candidate_rows.append({
            "id": hid,
            "description": desc,
            "discovery_non_overlapping": d_m,
            "holdout_non_overlapping": h_m,
            "holdout_delta_vs_baseline_pct": delta_vs_base,
            "holdout_ci95_low_pct": bs.get("ci95_low_pct"),
            "holdout_ci95_high_pct": bs.get("ci95_high_pct"),
            "holdout_p_positive_raw": bs.get("p_positive_raw", 1.0),
            "holdout_positive_folds": pos_folds,
            "holdout_folds_with_events": folds_with,
        })

    holm_p = holm_adjust([r["holdout_p_positive_raw"] for r in candidate_rows])
    for row, padj in zip(candidate_rows, holm_p):
        row["holdout_p_positive_holm"] = round(float(padj), 6)
        hm = row["holdout_non_overlapping"]
        mean_net = hm["mean_net_return_pct"]
        ci_low = row["holdout_ci95_low_pct"]
        validated = (
            hm["events"] >= 30
            and mean_net is not None and mean_net > 0
            and ci_low is not None and ci_low > 0
            and padj < 0.05
            and row["holdout_folds_with_events"] == len(HOLDOUT_FOLDS)
            and row["holdout_positive_folds"] == len(HOLDOUT_FOLDS)
        )
        row["verdict"] = "VALIDATED" if validated else "REJECTED"
        reasons = []
        if hm["events"] < 30:
            reasons.append("insufficient holdout events (<30)")
        if mean_net is None or mean_net <= 0:
            reasons.append("non-positive holdout mean net return")
        if ci_low is None or ci_low <= 0:
            reasons.append("95% CI includes or is below zero")
        if padj >= 0.05:
            reasons.append(f"Holm-adjusted p={padj:.4f} >= 0.05")
        if row["holdout_positive_folds"] < len(HOLDOUT_FOLDS):
            reasons.append(f"inconsistent across holdout folds ({row['holdout_positive_folds']}/{row['holdout_folds_with_events']})")
        row["rejection_reasons"] = [] if validated else reasons

    feature_distributions = {
        act: {fname: _summarize_distribution(dist_buckets[act][fname]) for fname in dist_features}
        for act in ("BUY", "SELL", "HOLD")
    }

    discovery_decompositions = {
        "by_side": _group_metrics(discovery_non, lambda e: e["side"]),
        "by_symbol_side": _group_metrics(discovery_non, lambda e: f"{e['symbol']} | {e['side']}"),
        "by_trend_regime": _group_metrics(discovery_non, lambda e: e["trend_regime"]),
        "by_volatility_regime": _group_metrics(discovery_non, lambda e: e["volatility_regime"]),
        "by_rsi_zone": _group_metrics(discovery_non, lambda e: e["rsi_zone"]),
        "by_confidence_bucket": _group_metrics(discovery_non, lambda e: e["confidence_bucket"]),
        "by_atr_pct_quartile": _quartile_breakdown(discovery_non, "atr_pct"),
        "by_abs_price_vs_ema21_quartile": _quartile_breakdown(discovery_non, "abs_price_vs_ema21"),
        "by_abs_momentum_10_quartile": _quartile_breakdown(discovery_non, "abs_momentum_10"),
        "by_volume_ratio_quartile": _quartile_breakdown(discovery_non, "volume_ratio"),
        "by_bb_position_quartile": _quartile_breakdown(discovery_non, "bb_position"),
    }

    return {
        "generated_at": generated.isoformat(),
        "status": "HEALTHY" if pair_status and all(p["status"] == "COMPLETE" for p in pair_status) else "PARTIAL",
        "source": "isolated market_feed.sqlite via read-only candle loader",
        "timeframe": timeframe,
        "horizon_hours": int(horizon),
        "symbols": [str(s).upper() for s in symbols],
        "assumptions": {
            "fee_pct_per_side": fee_pct,
            "slippage_pct_per_side": slippage_pct,
            "approx_round_trip_cost_pct": round(2.0 * (fee_pct + slippage_pct), 4),
            "entry": "next candle open (decision_index + 1)",
            "exit": f"candle close at decision_index + {horizon}",
            "discovery_folds": [f + 1 for f in DISCOVERY_FOLDS],
            "holdout_folds": [f + 1 for f in HOLDOUT_FOLDS],
            "bootstrap": f"{bootstrap_reps}-replicate synchronized circular 168h moving-block bootstrap within each holdout fold; Holm-adjusted across {len(hypotheses)} locked hypotheses",
        },
        "pair_status": pair_status,
        "baseline": {
            "discovery_non_overlapping": _metrics(discovery_non),
            "holdout_non_overlapping": holdout_baseline_metrics,
            "holdout_bootstrap": holdout_baseline_bs,
        },
        "discovery_feature_distributions": feature_distributions,
        "discovery_decompositions": discovery_decompositions,
        "locked_hypotheses_holdout": candidate_rows,
        "warnings": [
            "Diagnostic research only; not a portfolio backtest, forecast, or live trading recommendation.",
            "OHLCV open/close prices are proxies, not actual fills; bid/ask spread, order-book depth, queue priority, market impact, and venue execution are not modeled.",
            "Funding history is incomplete for the full-year sample (~179-day cap) and is excluded.",
            "Discovery decompositions (folds 1-3) are strictly exploratory; only pre-registered hypotheses evaluated on untouched holdout (folds 4-5) with Holm correction are tested.",
            "No strategy, risk, broker, or execution parameters were modified; trading_enabled=false; execution_enabled=false.",
        ],
        "trading_enabled": False,
        "execution_enabled": False,
    }


def render_markdown(report: dict[str, Any]) -> str:
    b_disc = report["baseline"]["discovery_non_overlapping"]
    b_hold = report["baseline"]["holdout_non_overlapping"]
    b_bs = report["baseline"].get("holdout_bootstrap", {})
    ci_txt = (
        f"[{b_bs['ci95_low_pct']:.4f}%, {b_bs['ci95_high_pct']:.4f}%]"
        if b_bs.get("ci95_low_pct") is not None and b_bs.get("ci95_high_pct") is not None
        else "n/a"
    )
    lines = [
        "# ATLAS Feature & Signal Diagnostic Study (Phase C)",
        "",
        f"Generated: {report['generated_at']} | Status: {report['status']} | Horizon: {report['horizon_hours']}h",
        "",
        "Research-only OHLCV proxy diagnostic. No strategy or execution settings were modified.",
        "",
        "## Baseline: Gross vs. Net Expectancy (Discovery vs. Untouched Holdout)",
        "",
        "| Split | N non-overlap | Gross win rate | Mean gross | Cost drag | Mean net | Net win rate | PF | Holdout 95% CI |",
        "|:--|--:|--:|--:|--:|--:|--:|--:|:--|",
        f"| Discovery (Folds 1-3) | {b_disc['events']} | {b_disc['gross_win_rate_pct']}% | {b_disc['mean_gross_return_pct']}% | {b_disc['mean_cost_drag_pct']}% | {b_disc['mean_net_return_pct']}% | {b_disc['net_win_rate_pct']}% | {b_disc['profit_factor']} | — |",
        f"| Holdout OOS (Folds 4-5) | {b_hold['events']} | {b_hold['gross_win_rate_pct']}% | {b_hold['mean_gross_return_pct']}% | {b_hold['mean_cost_drag_pct']}% | {b_hold['mean_net_return_pct']}% | {b_hold['net_win_rate_pct']}% | {b_hold['profit_factor']} | {ci_txt} |",
        "",
        "## Discovery Decompositions (Folds 1-3 Only — Exploratory)",
    ]

    for title, key in (
        ("By Side", "by_side"),
        ("By Trend Regime", "by_trend_regime"),
        ("By Volatility Regime", "by_volatility_regime"),
        ("By RSI Zone", "by_rsi_zone"),
        ("By Confidence Bucket", "by_confidence_bucket"),
    ):
        lines += ["", f"### {title}", "", "| Bucket | N | Gross win % | Mean gross | Mean net | PF |", "|:--|--:|--:|--:|--:|--:|"]
        for label, m in report["discovery_decompositions"][key].items():
            lines.append(
                f"| {label} | {m['events']} | {m['gross_win_rate_pct']}% | {m['mean_gross_return_pct']}% | {m['mean_net_return_pct']}% | {m['profit_factor']} |"
            )

    for title, key in (
        ("By ATR% Quartile", "by_atr_pct_quartile"),
        ("By |Price vs EMA21| Quartile", "by_abs_price_vs_ema21_quartile"),
        ("By Volume Ratio Quartile", "by_volume_ratio_quartile"),
        ("By Bollinger Band Position Quartile", "by_bb_position_quartile"),
    ):
        lines += ["", f"### {title}", "", "| Quartile | N | Gross win % | Mean gross | Mean net | PF |", "|:--|--:|--:|--:|--:|--:|"]
        for label, m in report["discovery_decompositions"][key].get("buckets", {}).items():
            lines.append(
                f"| {label} | {m['events']} | {m['gross_win_rate_pct']}% | {m['mean_gross_return_pct']}% | {m['mean_net_return_pct']}% | {m['profit_factor']} |"
            )

    lines += [
        "",
        "## Locked Hypotheses on Untouched Holdout (Folds 4-5, Holm-Corrected)",
        "",
        "| ID | Hypothesis | Disc N | Disc net | Hold N | Hold gross | Hold net | Delta vs base | Hold 95% CI | Pos folds | Holm p | Verdict |",
        "|:--|:--|--:|--:|--:|--:|--:|--:|:--|--:|--:|:--|",
    ]
    for row in report["locked_hypotheses_holdout"]:
        dm, hm = row["discovery_non_overlapping"], row["holdout_non_overlapping"]
        ci = (
            f"[{row['holdout_ci95_low_pct']:.4f}%, {row['holdout_ci95_high_pct']:.4f}%]"
            if row["holdout_ci95_low_pct"] is not None and row["holdout_ci95_high_pct"] is not None
            else "n/a"
        )
        lines.append(
            f"| {row['id']} | {row['description']} | {dm['events']} | {dm['mean_net_return_pct']}% | "
            f"{hm['events']} | {hm['mean_gross_return_pct']}% | {hm['mean_net_return_pct']}% | "
            f"{row['holdout_delta_vs_baseline_pct']}% | {ci} | "
            f"{row['holdout_positive_folds']}/{row['holdout_folds_with_events']} | "
            f"{row['holdout_p_positive_holm']:.4f} | **{row['verdict']}** |"
        )

    lines += ["", "## Limitations", ""]
    lines += [f"- {w}" for w in report["warnings"]]
    return "\n".join(lines) + "\n"


def main() -> int:
    report = run_feature_diagnostics()
    DEFAULT_OUTPUT.mkdir(parents=True, exist_ok=True)
    jp = DEFAULT_OUTPUT / "feature_signal_diagnostics_latest.json"
    mp = DEFAULT_OUTPUT / "feature_signal_diagnostics_latest.md"
    jp.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    mp.write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps({
        "status": report["status"],
        "baseline": report["baseline"],
        "validated_hypotheses": [r["id"] for r in report["locked_hypotheses_holdout"] if r["verdict"] == "VALIDATED"],
        "json": str(jp),
        "markdown": str(mp),
        "trading_enabled": report["trading_enabled"],
        "execution_enabled": report["execution_enabled"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
