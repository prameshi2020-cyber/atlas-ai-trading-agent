"""Standalone read-only Phase E alpha discovery module; research-only."""
from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from app.analysis.bootstrap_validation import _bootstrap_group_means, holm_adjust
from app.analysis.feed_regime_backtest import DEFAULT_DB, DEFAULT_SYMBOLS, load_closed_feed_candles

DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "reports" / "research"
WARMUP_BARS = 168
FOLDS = 5
DISCOVERY_FOLDS = (0, 1, 2)
HOLDOUT_FOLDS = (3, 4)
HORIZONS = (12, 24)
FEE_PCT_PER_SIDE = 0.10
BASE_SLIPPAGE_PCT_PER_SIDE = 0.05
STRESS_SLIPPAGE_PCT_PER_SIDE = 0.20  # 2*(0.10+0.20) = 0.60% (60 bps) round-trip
FAMILY_VERSION = "phase_e_v1"


def _causal_trend_regime(closes: np.ndarray, idx: int) -> str:
    if idx < 59:
        return "UNKNOWN"
    x = closes[idx - 59:idx + 1]
    close = float(x[-1])
    sma20 = float(np.mean(x[-20:]))
    sma50 = float(np.mean(x[-50:]))
    if not (math.isfinite(close) and math.isfinite(sma20) and math.isfinite(sma50) and sma50 > 0):
        return "UNKNOWN"
    r20 = (close / float(x[-21]) - 1.0) * 100.0
    slope = (close / float(x[-20]) - 1.0) * 100.0
    if r20 >= 1.5 and slope > 0 and close > sma20 and sma20 >= sma50:
        return "BULLISH"
    if r20 <= -1.5 and slope < 0 and close < sma20 and sma20 <= sma50:
        return "BEARISH"
    if abs(r20) < 1.5 and abs(sma20 / sma50 - 1.0) < 0.01:
        return "SIDEWAYS"
    return "MIXED"


def _compute_symbol_features(candles: pd.DataFrame) -> pd.DataFrame:
    """Strictly backward-looking structure and volatility features (no EMA/RSI/MACD)."""
    close = candles["close"].to_numpy(dtype=float)
    high = candles["high"].to_numpy(dtype=float)
    low = candles["low"].to_numpy(dtype=float)
    volume = candles["volume"].to_numpy(dtype=float)
    n = len(candles)

    prev_close = np.roll(close, 1)
    prev_close[0] = close[0]
    tr = np.maximum.reduce([
        high - low,
        np.abs(high - prev_close),
        np.abs(low - prev_close),
    ])
    atr_series = pd.Series(tr, index=candles.index)
    atr_14 = atr_series.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean().to_numpy(dtype=float)
    atr_base_168 = atr_series.rolling(window=168, min_periods=48).median().to_numpy(dtype=float)
    atr_ratio = np.divide(atr_14, atr_base_168, out=np.full(n, np.nan), where=atr_base_168 > 0)

    vol_series = pd.Series(volume, index=candles.index)
    vol_sma_20 = vol_series.rolling(window=20, min_periods=20).mean().to_numpy(dtype=float)
    vol_ratio = np.divide(volume, vol_sma_20, out=np.full(n, np.nan), where=vol_sma_20 > 0)

    high_s = pd.Series(high, index=candles.index)
    low_s = pd.Series(low, index=candles.index)
    prior_high_48 = high_s.shift(1).rolling(window=48, min_periods=48).max().to_numpy(dtype=float)
    prior_low_48 = low_s.shift(1).rolling(window=48, min_periods=48).min().to_numpy(dtype=float)

    ret_6 = pd.Series(close, index=candles.index).pct_change(6).to_numpy(dtype=float) * 100.0
    ret_12 = pd.Series(close, index=candles.index).pct_change(12).to_numpy(dtype=float) * 100.0
    ret_24 = pd.Series(close, index=candles.index).pct_change(24).to_numpy(dtype=float) * 100.0

    trend_regime = [_causal_trend_regime(close, i) for i in range(n)]

    return pd.DataFrame({
        "timestamp": candles["timestamp"],
        "open": candles["open"],
        "high": candles["high"],
        "low": candles["low"],
        "close": candles["close"],
        "volume": candles["volume"],
        "atr_ratio_168": atr_ratio,
        "vol_ratio_20": vol_ratio,
        "prior_high_48": prior_high_48,
        "prior_low_48": prior_low_48,
        "ret_6": ret_6,
        "ret_12": ret_12,
        "ret_24": ret_24,
        "trend_regime": trend_regime,
    })


def align_cross_asset_frames(
    frames_by_symbol: dict[str, pd.DataFrame],
) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    """Inner-join closed candle frames on exact UTC timestamps to prevent cross-asset leakage."""
    symbols = sorted(str(s).upper() for s in frames_by_symbol)
    if len(symbols) < 2:
        raise ValueError("at least two symbols are required for cross-asset alignment")

    cleaned: dict[str, pd.DataFrame] = {}
    raw_counts: dict[str, int] = {}
    common_index: pd.DatetimeIndex | None = None

    for sym in symbols:
        df = frames_by_symbol[sym].copy()
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
        df = df.dropna(subset=["timestamp"]).drop_duplicates("timestamp").sort_values("timestamp")
        raw_counts[sym] = int(len(df))
        idx = pd.DatetimeIndex(df["timestamp"])
        common_index = idx if common_index is None else common_index.intersection(idx)
        cleaned[sym] = df.set_index("timestamp")

    assert common_index is not None
    common_index = common_index.sort_values()

    aligned: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        sub = cleaned[sym].reindex(common_index).reset_index()
        aligned[sym] = _compute_symbol_features(sub)

    # Equal-weight basket causal return at each aligned timestamp.
    basket_ret_12 = np.mean([aligned[s]["ret_12"].to_numpy(dtype=float) for s in symbols], axis=0)
    basket_ret_24 = np.mean([aligned[s]["ret_24"].to_numpy(dtype=float) for s in symbols], axis=0)
    for sym in symbols:
        aligned[sym]["basket_ret_12"] = basket_ret_12
        aligned[sym]["basket_ret_24"] = basket_ret_24
        aligned[sym]["rel_ret_12"] = aligned[sym]["ret_12"].to_numpy(dtype=float) - basket_ret_12
        aligned[sym]["rel_ret_24"] = aligned[sym]["ret_24"].to_numpy(dtype=float) - basket_ret_24

    meta = {
        "symbols": symbols,
        "raw_rows_per_symbol": raw_counts,
        "aligned_bars": int(len(common_index)),
        "dropped_unaligned_bars": {s: int(raw_counts[s] - len(common_index)) for s in symbols},
        "start": common_index[0].isoformat() if len(common_index) else None,
        "end": common_index[-1].isoformat() if len(common_index) else None,
    }
    return aligned, meta


def _price_event(
    frame: pd.DataFrame,
    decision_index: int,
    horizon: int,
    side: str,
    fee_pct: float,
    slippage_pct: float,
) -> dict[str, float] | None:
    entry_index = decision_index + 1
    exit_index = decision_index + horizon
    if entry_index < 0 or exit_index < entry_index or exit_index >= len(frame):
        return None
    op = float(frame.iloc[entry_index]["open"])
    cl = float(frame.iloc[exit_index]["close"])
    if not (math.isfinite(op) and math.isfinite(cl) and op > 0 and cl > 0):
        return None
    fee = fee_pct / 100.0
    slip = slippage_pct / 100.0
    if side == "BUY":
        en = op * (1.0 + slip)
        ex = cl * (1.0 - slip)
        gross = (cl / op - 1.0) * 100.0
        net = (ex / en - 1.0 - fee * (1.0 + ex / en)) * 100.0
    elif side == "SELL":
        en = op * (1.0 - slip)
        ex = cl * (1.0 + slip)
        gross = ((op - cl) / op) * 100.0
        net = ((en - ex) / en - fee * (1.0 + ex / en)) * 100.0
    else:
        return None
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
            "events": 0,
            "mean_gross_return_pct": None,
            "mean_net_return_pct": None,
            "median_net_return_pct": None,
            "gross_win_rate_pct": None,
            "net_win_rate_pct": None,
            "profit_factor": None,
        }
    gross = np.asarray([e["gross_return_pct"] for e in events], dtype=float)
    net = np.asarray([e["net_return_pct"] for e in events], dtype=float)
    wins = net[net > 0]
    losses = net[net < 0]
    pf = round(float(wins.sum() / abs(losses.sum())), 4) if len(losses) and abs(losses.sum()) > 0 else None
    return {
        "events": int(len(events)),
        "mean_gross_return_pct": round(float(gross.mean()), 4),
        "mean_net_return_pct": round(float(net.mean()), 4),
        "median_net_return_pct": round(float(np.median(net)), 4),
        "gross_win_rate_pct": round(float(np.mean(gross > 0) * 100.0), 2),
        "net_win_rate_pct": round(float(np.mean(net > 0) * 100.0), 2),
        "profit_factor": pf,
    }


def _signal_structure_breakout(row: pd.Series) -> str | None:
    close = float(row["close"])
    hi = float(row["prior_high_48"])
    lo = float(row["prior_low_48"])
    reg = str(row["trend_regime"])
    if not (math.isfinite(hi) and math.isfinite(lo)):
        return None
    if close > hi and reg != "BEARISH":
        return "BUY"
    if close < lo and reg != "BULLISH":
        return "SELL"
    return None


def _signal_vol_squeeze_break(row: pd.Series) -> str | None:
    atr_r = float(row["atr_ratio_168"])
    vol_r = float(row["vol_ratio_20"])
    ret_6 = float(row["ret_6"])
    if not (math.isfinite(atr_r) and math.isfinite(vol_r) and math.isfinite(ret_6)):
        return None
    if atr_r <= 0.85 and 1.0 <= vol_r <= 1.48:
        if ret_6 > 0.5:
            return "BUY"
        if ret_6 < -0.5:
            return "SELL"
    return None


def _signal_cross_asset_divergence(row: pd.Series) -> str | None:
    rel_12 = float(row["rel_ret_12"])
    basket_24 = float(row["basket_ret_24"])
    if not (math.isfinite(rel_12) and math.isfinite(basket_24)):
        return None
    if rel_12 <= -1.5 and basket_24 > 0.5:
        return "BUY"
    if rel_12 >= 1.5 and basket_24 < -0.5:
        return "SELL"
    return None


SIGNAL_FAMILIES: dict[str, tuple[str, Callable[[pd.Series], str | None]]] = {
    "F1_market_structure_breakout": (
        "48-bar prior high/low breakout gated against opposing causal trend regime",
        _signal_structure_breakout,
    ),
    "F2_vol_squeeze_mid_volume": (
        "ATR168 compression (<=0.85x) with non-exhausted volume (1.0-1.48x) and 6h return continuation",
        _signal_vol_squeeze_break,
    ),
    "F3_cross_asset_divergence": (
        "12h cross-asset laggard rebound vs basket trend (-1.5% rel vs +0.5% basket; symmetric short)",
        _signal_cross_asset_divergence,
    ),
}


def hypothesis_registry_hash() -> str:
    spec = {
        "version": FAMILY_VERSION,
        "horizons": list(HORIZONS),
        "discovery_folds": [f + 1 for f in DISCOVERY_FOLDS],
        "holdout_folds": [f + 1 for f in HOLDOUT_FOLDS],
        "base_cost_bps": 30,
        "stress_cost_bps": 60,
        "families": {k: desc for k, (desc, _) in sorted(SIGNAL_FAMILIES.items())},
    }
    encoded = json.dumps(spec, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def run_alpha_discovery(
    *,
    db_path: str | Path = DEFAULT_DB,
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS,
    timeframe: str = "1h",
    horizons: tuple[int, ...] = HORIZONS,
    bootstrap_reps: int = 500,
    seed: int = 20261224,
    now: datetime | None = None,
    frames_override: dict[str, pd.DataFrame] | None = None,
) -> dict[str, Any]:
    """Run Phase E alpha discovery with locked hypothesis hash and Holm correction."""
    if not horizons or any(h < 1 for h in horizons):
        raise ValueError("horizons must be positive integers")

    generated = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    raw_frames: dict[str, pd.DataFrame] = {}
    quality_meta: dict[str, Any] = {}

    if frames_override is not None:
        raw_frames = {str(k).upper(): v.copy() for k, v in frames_override.items()}
        for sym in raw_frames:
            quality_meta[sym] = {"source": "override", "rows_closed": int(len(raw_frames[sym]))}
    else:
        for raw_sym in symbols:
            sym = str(raw_sym).upper()
            candles, meta = load_closed_feed_candles(db_path, sym, timeframe, now=generated)
            raw_frames[sym] = candles
            quality_meta[sym] = meta

    aligned_frames, align_meta = align_cross_asset_frames(raw_frames)
    aligned_syms = align_meta["symbols"]
    n_bars = align_meta["aligned_bars"]
    max_h = max(horizons)
    if n_bars < WARMUP_BARS + max_h + 50:
        raise ValueError("insufficient aligned closed candles for Phase E discovery/holdout")

    fold_size = max(1, (n_bars - WARMUP_BARS) // FOLDS)
    locked_hash = hypothesis_registry_hash()

    # Step 1: Collect events strictly per horizon x family.
    events_by_key: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for h in horizons:
        for fam_id, (_desc, fn) in SIGNAL_FAMILIES.items():
            ev_list: list[dict[str, Any]] = []
            for sym in aligned_syms:
                frame = aligned_frames[sym]
                for idx in range(WARMUP_BARS, n_bars - h):
                    fold = min(FOLDS - 1, (idx - WARMUP_BARS) // fold_size)
                    fold_start = WARMUP_BARS + fold * fold_size
                    fold_end = n_bars if fold == FOLDS - 1 else min(n_bars, fold_start + fold_size)
                    if idx + h >= fold_end:
                        continue
                    side = fn(frame.iloc[idx])
                    if side is None:
                        continue
                    p_base = _price_event(frame, idx, h, side, FEE_PCT_PER_SIDE, BASE_SLIPPAGE_PCT_PER_SIDE)
                    p_stress = _price_event(frame, idx, h, side, FEE_PCT_PER_SIDE, STRESS_SLIPPAGE_PCT_PER_SIDE)
                    if p_base is None or p_stress is None:
                        continue
                    ev_list.append({
                        "symbol": sym,
                        "side": side,
                        "decision_index": int(idx),
                        "oos_fold": int(fold),
                        "decision_at": frame.iloc[idx]["timestamp"].isoformat(),
                        "fold_start": frame.iloc[fold_start]["timestamp"].isoformat(),
                        "fold_end": frame.iloc[fold_end - 1]["timestamp"].isoformat(),
                        "gross_return_pct": p_base["gross_return_pct"],
                        "net_return_pct": p_base["net_return_pct"],
                        "cost_drag_pct": p_base["cost_drag_pct"],
                        "stress_net_return_pct": p_stress["net_return_pct"],
                        "entry_index": p_base["entry_index"],
                        "exit_index": p_base["exit_index"],
                    })
            events_by_key[(h, fam_id)] = ev_list

    # Step 2: Discovery selection (Folds 1-3 only).
    discovery_summaries: list[dict[str, Any]] = []
    for h in horizons:
        for fam_id, (desc, _fn) in SIGNAL_FAMILIES.items():
            evs = events_by_key[(h, fam_id)]
            d_non = _non_overlapping([e for e in evs if e["oos_fold"] in DISCOVERY_FOLDS])
            dm = _metrics(d_non)
            discovery_summaries.append({
                "horizon_hours": int(h),
                "family_id": fam_id,
                "description": desc,
                "discovery_non_overlapping": dm,
            })

    # Step 3: Locked evaluation across all 5 folds and untouched Holdout (Folds 4-5).
    candidate_rows: list[dict[str, Any]] = []
    m_total = len(horizons) * len(SIGNAL_FAMILIES)
    for seq, (h, fam_id) in enumerate(
        [(h, f) for h in horizons for f in SIGNAL_FAMILIES], start=1
    ):
        desc, _fn = SIGNAL_FAMILIES[fam_id]
        evs = events_by_key[(h, fam_id)]
        d_non = _non_overlapping([e for e in evs if e["oos_fold"] in DISCOVERY_FOLDS])
        h_raw = [e for e in evs if e["oos_fold"] in HOLDOUT_FOLDS]
        h_non = _non_overlapping(h_raw)
        hm = _metrics(h_non)

        stress_h_non = [
            {**e, "net_return_pct": e["stress_net_return_pct"]} for e in h_non
        ]
        hm_stress = _metrics(stress_h_non)

        bs = _bootstrap_group_means(
            h_raw, lambda _e: fam_id, reps=bootstrap_reps, block_hours=168, seed=seed + seq * 101,
        ).get(fam_id, {})

        per_fold: list[dict[str, Any]] = []
        pos_folds = 0
        folds_with_events = 0
        for f in range(FOLDS):
            f_non = _non_overlapping([e for e in evs if e["oos_fold"] == f])
            fm = _metrics(f_non)
            f_mean = fm["mean_net_return_pct"]
            if fm["events"] > 0:
                folds_with_events += 1
                if f_mean is not None and f_mean > 0:
                    pos_folds += 1
            per_fold.append({
                "fold": f + 1,
                "split": "DISCOVERY" if f in DISCOVERY_FOLDS else "HOLDOUT",
                **fm,
            })

        holdout_pos_folds = sum(
            1 for row in per_fold
            if row["split"] == "HOLDOUT" and row["events"] > 0 and (row["mean_net_return_pct"] or 0.0) > 0
        )
        holdout_folds_with = sum(
            1 for row in per_fold if row["split"] == "HOLDOUT" and row["events"] > 0
        )

        candidate_rows.append({
            "id": f"{fam_id}_{h}h",
            "family_id": fam_id,
            "horizon_hours": int(h),
            "description": desc,
            "discovery_non_overlapping": _metrics(d_non),
            "holdout_non_overlapping_30bps": hm,
            "holdout_non_overlapping_60bps": hm_stress,
            "holdout_ci95_low_pct": bs.get("ci95_low_pct"),
            "holdout_ci95_high_pct": bs.get("ci95_high_pct"),
            "holdout_p_positive_raw": bs.get("p_positive_raw", 1.0),
            "holdout_positive_folds": holdout_pos_folds,
            "holdout_folds_with_events": holdout_folds_with,
            "all_folds_positive_count": pos_folds,
            "all_folds_with_events": folds_with_events,
            "per_fold": per_fold,
        })

    holm_p = holm_adjust([r["holdout_p_positive_raw"] for r in candidate_rows])
    validated_ids: list[str] = []
    for row, padj in zip(candidate_rows, holm_p):
        row["holdout_p_positive_holm"] = round(float(padj), 6)
        hm30 = row["holdout_non_overlapping_30bps"]
        hm60 = row["holdout_non_overlapping_60bps"]
        mean30 = hm30["mean_net_return_pct"]
        mean60 = hm60["mean_net_return_pct"]
        ci_low = row["holdout_ci95_low_pct"]
        passed = (
            hm30["events"] >= 30
            and mean30 is not None and mean30 > 0.0
            and mean60 is not None and mean60 > 0.0
            and ci_low is not None and ci_low > 0.0
            and padj < 0.05
            and row["holdout_folds_with_events"] == len(HOLDOUT_FOLDS)
            and row["holdout_positive_folds"] == len(HOLDOUT_FOLDS)
        )
        row["verdict"] = "VALIDATED" if passed else "REJECTED"
        if passed:
            validated_ids.append(row["id"])

    return {
        "generated_at": generated.isoformat(),
        "status": "HEALTHY",
        "phase": "E",
        "family_version": FAMILY_VERSION,
        "locked_hypothesis_hash": locked_hash,
        "source": "isolated market_feed.sqlite via read-only candle loader",
        "timeframe": timeframe,
        "alignment": align_meta,
        "data_quality": quality_meta,
        "cost_model": {
            "fee_pct_per_side": FEE_PCT_PER_SIDE,
            "base_slippage_pct_per_side": BASE_SLIPPAGE_PCT_PER_SIDE,
            "base_round_trip_pct": round(2.0 * (FEE_PCT_PER_SIDE + BASE_SLIPPAGE_PCT_PER_SIDE), 4),
            "stress_slippage_pct_per_side": STRESS_SLIPPAGE_PCT_PER_SIDE,
            "stress_round_trip_pct": round(2.0 * (FEE_PCT_PER_SIDE + STRESS_SLIPPAGE_PCT_PER_SIDE), 4),
            "cost_applications_per_trade": 2,
        },
        "multiple_testing": {
            "m_total": int(m_total),
            "correction": "Holm step-down on one-sided positive holdout net-return bootstrap p-values",
            "bootstrap": f"{bootstrap_reps}-replicate synchronized circular 168h moving-block bootstrap within each holdout fold",
        },
        "discovery_summaries": discovery_summaries,
        "candidates": candidate_rows,
        "validated_candidate_ids": validated_ids,
        "negative_result_preserved": len(validated_ids) == 0,
        "funding_coverage": {
            "full_one_year_available": False,
            "synthetic_or_proxy_used": False,
            "note": "Historical funding is incomplete for the full one-year OHLCV sample; gate remains blocked.",
        },
        "warnings": [
            "Research-only Phase E discovery; independent of StrategyEngine; no live execution or promotion.",
            "OHLCV open/close fills are proxies; spread, order-book depth, queue priority, and impact are unmodeled.",
            "Funding history is incomplete for the full 1-year sample; no synthetic funding is substituted.",
        ],
        "advisory_only": True,
        "trading_enabled": False,
        "execution_enabled": False,
        "live_trading_authorized": False,
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# ATLAS Research Phase E — New Alpha Discovery",
        "",
        f"Generated: {report['generated_at']} | Status: {report['status']} | Hash: `{report['locked_hypothesis_hash'][:16]}`",
        "",
        f"Comparisons (`M_total`): **{report['multiple_testing']['m_total']}** | Validated: **{len(report['validated_candidate_ids'])}** | Negative result preserved: **{report['negative_result_preserved']}**",
        "",
        "## Holdout Summary (Folds 4-5, Holm-Corrected)",
        "",
        "| Candidate | Disc N | Disc net | Hold N | Hold gross | Hold net (30bps) | Hold net (60bps) | 95% CI | Pos folds | Holm p | Verdict |",
        "|:--|:--|--:|--:|--:|--:|--:|:--|--:|--:|:--|",
    ]
    for c in report["candidates"]:
        dn = c["discovery_non_overlapping"]
        h30 = c["holdout_non_overlapping_30bps"]
        h60 = c["holdout_non_overlapping_60bps"]
        ci = (
            f"[{c['holdout_ci95_low_pct']:.4f}%, {c['holdout_ci95_high_pct']:.4f}%]"
            if c["holdout_ci95_low_pct"] is not None and c["holdout_ci95_high_pct"] is not None
            else "n/a"
        )
        lines.append(
            f"| {c['id']} | {dn['events']} | {dn['mean_net_return_pct']}% | {h30['events']} | "
            f"{h30['mean_gross_return_pct']}% | {h30['mean_net_return_pct']}% | {h60['mean_net_return_pct']}% | "
            f"{ci} | {c['holdout_positive_folds']}/{c['holdout_folds_with_events']} | "
            f"{c['holdout_p_positive_holm']:.4f} | **{c['verdict']}** |"
        )

    lines += ["", "## Per-Fold Non-Overlapping Net Returns (Folds 1-5)", ""]
    for c in report["candidates"]:
        parts = [
            f"F{pf['fold']}({pf['split'][0]}): N={pf['events']}, net={pf['mean_net_return_pct']}%, PF={pf['profit_factor']}"
            for pf in c["per_fold"]
        ]
        lines.append(f"- **{c['id']}**: " + " | ".join(parts))

    lines += ["", "## Limitations & Safety", ""]
    lines += [f"- {w}" for w in report["warnings"]]
    return "\n".join(lines) + "\n"


def main() -> int:
    report = run_alpha_discovery()
    DEFAULT_OUTPUT.mkdir(parents=True, exist_ok=True)
    jp = DEFAULT_OUTPUT / "alpha_discovery_latest.json"
    mp = DEFAULT_OUTPUT / "alpha_discovery_latest.md"
    jp.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    mp.write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps({
        "status": report["status"],
        "locked_hypothesis_hash": report["locked_hypothesis_hash"],
        "m_total": report["multiple_testing"]["m_total"],
        "validated_candidate_ids": report["validated_candidate_ids"],
        "negative_result_preserved": report["negative_result_preserved"],
        "json": str(jp),
        "markdown": str(mp),
        "execution_enabled": report["execution_enabled"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
