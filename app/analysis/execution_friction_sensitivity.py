"""Offline execution-friction sensitivity; OHLCV proxy only, never order execution."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from app.analysis.atr_sensitivity import _build_features
from app.analysis.bootstrap_validation import _bootstrap_group_means
from app.analysis.feed_regime_backtest import DEFAULT_DB, DEFAULT_SYMBOLS, load_closed_feed_candles
from app.analysis.strategy import StrategyEngine

DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "reports" / "research"
DEFAULT_HORIZONS = (1, 3, 6, 12)
DEFAULT_ENTRY_DELAYS = (0, 1, 2)
DEFAULT_EXIT_DELAYS = (0, 1, 2)
DEFAULT_SLIPPAGE_MULTIPLIERS = (1, 2, 3)
WARMUP_BARS = 168
FOLDS = 5


def _price_event(candles, entry_index, exit_index, side, fee_pct, slippage_pct):
    """Price a hypothetical open-to-close event; returns None for impossible timing."""
    if entry_index < 0 or exit_index < entry_index or exit_index >= len(candles):
        return None
    if side not in ("BUY", "SELL"):
        raise ValueError("side must be BUY or SELL")
    entry = float(candles.iloc[entry_index].open)
    exit_ = float(candles.iloc[exit_index].close)
    if not np.isfinite(entry) or not np.isfinite(exit_) or entry <= 0 or exit_ <= 0:
        return None
    fee, slip = fee_pct / 100.0, slippage_pct / 100.0
    if side == "BUY":
        fill_entry, fill_exit = entry * (1 + slip), exit_ * (1 - slip)
        gross = (exit_ / entry - 1) * 100
        net = (fill_exit / fill_entry - 1 - fee * (1 + fill_exit / fill_entry)) * 100
    else:
        fill_entry, fill_exit = entry * (1 - slip), exit_ * (1 + slip)
        gross = ((entry - exit_) / entry) * 100
        net = ((fill_entry - fill_exit) / fill_entry - fee * (1 + fill_exit / fill_entry)) * 100
    return {
        "gross_return_pct": float(gross),
        "net_return_pct": float(net),
        "entry_price": entry,
        "exit_price": exit_,
        "entry_index": int(entry_index),
        "exit_index": int(exit_index),
    }


def _metrics(events):
    if not events:
        return {"events": 0, "mean_net_return_pct": None, "median_net_return_pct": None,
                "win_rate_pct": None, "profit_factor": None}
    values = np.asarray([e["net_return_pct"] for e in events], dtype=float)
    wins, losses = values[values > 0], values[values < 0]
    return {
        "events": int(len(events)),
        "mean_net_return_pct": round(float(values.mean()), 6),
        "median_net_return_pct": round(float(np.median(values)), 6),
        "win_rate_pct": round(float(np.mean(values > 0) * 100), 4),
        "profit_factor": round(float(wins.sum() / abs(losses.sum())), 6)
            if len(losses) and abs(losses.sum()) > 0 else None,
    }


def _non_overlapping(events):
    groups = defaultdict(list)
    for event in events:
        groups[(event["symbol"], event["side"])].append(event)
    selected = []
    for rows in groups.values():
        last_exit = -1
        for event in sorted(rows, key=lambda x: x["decision_index"]):
            if event["decision_index"] > last_exit:
                selected.append(event)
                last_exit = event["exit_index"]
    return selected


def _trend(candles, index):
    if index < 59:
        return "UNKNOWN"
    x = candles.close.iloc[index - 59:index + 1].to_numpy(dtype=float)
    close, sma20, sma50 = float(x[-1]), float(np.mean(x[-20:])), float(np.mean(x[-50:]))
    r20 = (close / float(x[-21]) - 1) * 100
    slope = (close / float(x[-20]) - 1) * 100
    if r20 >= 1.5 and slope > 0 and close > sma20 and sma20 >= sma50:
        return "BULLISH"
    if r20 <= -1.5 and slope < 0 and close < sma20 and sma20 <= sma50:
        return "BEARISH"
    if abs(r20) < 1.5 and abs(sma20 / sma50 - 1) < .01:
        return "SIDEWAYS"
    return "MIXED"


def run_sensitivity(*, db_path=DEFAULT_DB, symbols=DEFAULT_SYMBOLS, timeframe="1h",
                    horizons=DEFAULT_HORIZONS, entry_delays=DEFAULT_ENTRY_DELAYS,
                    exit_delays=DEFAULT_EXIT_DELAYS, slippage_multipliers=DEFAULT_SLIPPAGE_MULTIPLIERS,
                    fee_pct=.10, base_slippage_pct=.05, now=None):
    """Generate descriptive OOS event sensitivities from the isolated, read-only OHLCV feed."""
    if not symbols or not horizons or any(int(x) < 1 for x in horizons):
        raise ValueError("symbols and positive horizons are required")
    if any(int(x) < 0 for x in (*entry_delays, *exit_delays)):
        raise ValueError("delay values must be non-negative")
    if not 0 <= fee_pct < 100 or not 0 <= base_slippage_pct < 100:
        raise ValueError("invalid cost assumptions")
    generated = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    scenario_events = {}
    pair_status = []
    max_exit_delay = max(exit_delays)
    for symbol in symbols:
        symbol = symbol.upper()
        candles, quality = load_closed_feed_candles(db_path, symbol, timeframe, now=generated)
        if len(candles) < WARMUP_BARS + max(horizons) + max_exit_delay + 60:
            pair_status.append({"symbol": symbol, "status": "INSUFFICIENT_DATA", "quality": quality})
            continue
        features = _build_features(candles, fast_period=9, slow_period=21, atr_period=14)
        engine = StrategyEngine()
        fold_size = max(1, (len(candles) - WARMUP_BARS) // FOLDS)
        max_horizon = max(horizons)
        for index in range(59, len(candles) - max_horizon - max_exit_delay):
            row = features.iloc[index]
            required = ["rsi_14", "macd_histogram", "price_vs_ema21",
                        "price_vs_sma50", "momentum_10", "momentum_20"]
            if row[required].isna().any():
                continue
            # StrategyEngine reads only features.iloc[-1]; passing the full prefix
            # copies an ever-growing frame on every bar (quadratic total work).
            # A one-row frame is behaviorally identical and keeps this loop O(n).
            signal = engine.generate_signal(symbol=symbol, features=features.iloc[index:index + 1])
            if signal.action not in ("BUY", "SELL"):
                continue
            regime = _trend(candles, index)
            fold = None
            if index >= WARMUP_BARS:
                fold = min(FOLDS - 1, (index - WARMUP_BARS) // fold_size)
                fold_start = WARMUP_BARS + fold * fold_size
                fold_end = len(candles) if fold == FOLDS - 1 else min(len(candles), fold_start + fold_size)
            for horizon in horizons:
                for entry_delay in entry_delays:
                    entry_index = index + 1 + entry_delay
                    for exit_delay in exit_delays:
                        exit_index = index + horizon + exit_delay
                        if exit_index < entry_index or exit_index >= len(candles):
                            continue
                        # Only score outcomes wholly contained in their decision fold.
                        if fold is None or exit_index >= fold_end:
                            continue
                        for slip_mult in slippage_multipliers:
                            slip = base_slippage_pct * slip_mult
                            priced = _price_event(candles, entry_index, exit_index,
                                                  signal.action, fee_pct, slip)
                            if priced is None:
                                continue
                            common = {
                                "symbol": symbol, "side": signal.action, "regime": regime,
                                "decision_index": index, "exit_index": exit_index,
                                "oos_fold": int(fold),
                                "decision_at": candles.iloc[index].timestamp.isoformat(),
                                "fold_start": candles.iloc[fold_start].timestamp.isoformat(),
                                "fold_end": candles.iloc[fold_end - 1].timestamp.isoformat(),
                                **priced,
                            }
                            variants = ["raw"]
                            if ((signal.action == "BUY" and regime == "BULLISH") or
                                    (signal.action == "SELL" and regime == "BEARISH")):
                                variants.append("regime_gated")
                            for variant in variants:
                                key = (int(horizon), int(entry_delay), int(exit_delay),
                                       int(slip_mult), variant)
                                scenario_events.setdefault(key, []).append(common)
        pair_status.append({"symbol": symbol, "status": "COMPLETE", "quality": quality})

    rows = []
    delay_bootstrap = []
    # CI and fold-stability diagnostics are computed for the base slippage
    # assumption only. Other slippage multipliers remain descriptive stress tests.
    for key in sorted(scenario_events):
        horizon, entry_delay, exit_delay, slip_mult, variant = key
        if slip_mult != min(slippage_multipliers):
            continue
        events = scenario_events[key]
        selected = _non_overlapping(events)
        bootstrap = _bootstrap_group_means(
            events, lambda _event: "ALL_EVENTS",
            reps=500, block_hours=168,
            seed=20261224 + horizon * 10000 + entry_delay * 1000 + exit_delay * 100 + (0 if variant == "raw" else 1),
        ).get("ALL_EVENTS", {})
        fold_rows = []
        for fold_id in range(FOLDS):
            fold_events = [event for event in selected if event["oos_fold"] == fold_id]
            fold_rows.append({
                "fold": fold_id + 1,
                "events": len(fold_events),
                "mean_net_return_pct": _metrics(fold_events)["mean_net_return_pct"],
                "profit_factor": _metrics(fold_events)["profit_factor"],
            })
        delay_bootstrap.append({
            "horizon_hours": horizon,
            "entry_delay_bars": entry_delay,
            "exit_delay_bars": exit_delay,
            "variant": variant,
            "slippage_pct_per_side": round(base_slippage_pct * slip_mult, 6),
            "non_overlapping": _metrics(selected),
            "ci95_low_pct": bootstrap.get("ci95_low_pct"),
            "ci95_high_pct": bootstrap.get("ci95_high_pct"),
            "bootstrap_valid_replicates": bootstrap.get("bootstrap_valid_replicates", 0),
            "positive_folds": sum(1 for fold in fold_rows if fold["mean_net_return_pct"] is not None and fold["mean_net_return_pct"] > 0),
            "folds_with_events": sum(1 for fold in fold_rows if fold["events"] > 0),
            "folds": fold_rows,
        })
    for key in sorted(scenario_events):
        horizon, entry_delay, exit_delay, slip_mult, variant = key
        events = scenario_events[key]
        selected = _non_overlapping(events)
        by_symbol_side = {}
        groups = defaultdict(list)
        for event in selected:
            groups[f'{event["symbol"]} | {event["side"]}'].append(event)
        for label, group in sorted(groups.items()):
            by_symbol_side[label] = _metrics(group)
        rows.append({
            "horizon_hours": horizon,
            "entry_delay_bars_after_next_open": entry_delay,
            "exit_delay_bars_after_baseline_close": exit_delay,
            "effective_hold_bars": int(horizon + exit_delay - entry_delay),
            "fee_pct_per_side": fee_pct,
            "slippage_pct_per_side": round(base_slippage_pct * slip_mult, 6),
            "variant": variant,
            "all_oos_events": _metrics(events),
            "greedy_non_overlapping_oos": _metrics(selected),
            "non_overlapping_by_symbol_side": by_symbol_side,
        })
    return {
        "generated_at": generated.isoformat(),
        "status": "HEALTHY" if pair_status and all(x["status"] == "COMPLETE" for x in pair_status) else "PARTIAL",
        "source": "isolated market_feed.sqlite via read-only candle loader",
        "timeframe": timeframe,
        "symbols": [str(x).upper() for x in symbols],
        "assumptions": {
            "fee_pct_per_side": fee_pct,
            "base_slippage_pct_per_side": base_slippage_pct,
            "slippage_multipliers": list(slippage_multipliers),
            "entry_delay_definition": "0 = next candle open (decision_index + 1); 1 = following hourly candle open; etc.",
            "exit_delay_definition": "0 = baseline close at decision_index + horizon; positive values extend exit by that many hourly closes. Because exit is signal-anchored, delayed entry shortens the effective holding period (effective_hold_bars = horizon + exit_delay - entry_delay).",
            "same_candle_boundary": "exit_index == entry_index is valid (1-bar open-to-close hold); only exit_index < entry_index is excluded.",
            "oos": "five chronological folds after 168-hour warm-up; full outcome must close inside the decision fold",
            "selection": "greedy non-overlap per symbol and side (decision_index > last_exit); not a portfolio simulation",
        },
        "pair_status": pair_status,
        "scenario_count": len(rows),
        "scenarios": rows,
        "delay_bootstrap": delay_bootstrap,
        "delay_bootstrap_method": "500-replicate synchronized circular 168-hour moving-block bootstrap within each chronological OOS fold; greedy non-overlap per symbol and side; base slippage only; exploratory CIs are not multiplicity-adjusted.",

        "warnings": [
            "This is a descriptive event-study sensitivity, not a portfolio backtest or forecast.",
            "OHLCV open/close prices are proxies, not actual fills; this analysis does not model bid/ask spread, order-book depth, queue priority, market impact, intrabar path, or venue-specific execution.",
            "Slippage multipliers are explicit stress assumptions, not empirically estimated execution costs.",
            "Exit is anchored to decision_index + horizon + exit_delay, so delayed entry shortens the effective holding period (effective_hold_bars = horizon + exit_delay - entry_delay); same-candle open-to-close holds (exit_index == entry_index) are included, and only impossible cases where exit precedes entry (exit_index < entry_index) are excluded.",
            "Events are not independent; greedy non-overlap is not a capital-allocation simulation.",
            "Funding history is incomplete for the full-year OHLCV sample (capped at ~179 days) and is not included.",
            "No strategy, risk, broker, order-routing, or execution settings are modified; trading_enabled=false; execution_enabled=false.",
        ],
        "trading_enabled": False,
        "execution_enabled": False,
    }


def render_markdown(report):
    lines = [
        "# ATLAS Execution-Friction Sensitivity",
        "",
        f"Generated: {report['generated_at']} | Status: {report['status']}",
        "",
        "Research-only OHLCV proxy. No live execution. Market-feed database is read-only.",
        "",
        "## Method",
        "",
        "- Entry delay 0 means the next candle open (`decision_index + 1`); 1 and 2 defer entry by additional hourly bars.",
        "- Exit delay 0 means the signal-anchored baseline close (`decision_index + horizon`); 1 and 2 extend exit by additional hourly bars. Delayed entry therefore shortens the effective holding interval (`horizon + exit_delay - entry_delay` bars).",
        "- Same-candle open-to-close holds (`exit_index == entry_index`, 1-bar hold) are included; only `exit_index < entry_index` is excluded.",
        "- Fee is fixed at 0.10% per side; slippage is stressed at 0.05%, 0.10%, and 0.15% per side.",
        "- Five chronological OOS folds; an event must fully exit within its own fold.",
        "- Non-overlap is greedy per symbol and side, not a portfolio simulation.",
        "",
        "## OOS scenario results",
        "",
        "| H | Variant | Entry delay | Exit delay | Slip/side | OOS events | Non-overlap | Mean net | PF |",
        "|--:|:--|--:|--:|--:|--:|--:|--:|--:|",
    ]
    for row in report["scenarios"]:
        all_m, non = row["all_oos_events"], row["greedy_non_overlapping_oos"]
        mean = non["mean_net_return_pct"]
        mean_text = "—" if mean is None else f"{mean:.4f}%"
        pf = "—" if non["profit_factor"] is None else non["profit_factor"]
        lines.append(
            f"| {row['horizon_hours']}h | {row['variant']} | "
            f"{row['entry_delay_bars_after_next_open']} | "
            f"{row['exit_delay_bars_after_baseline_close']} | "
            f"{row['slippage_pct_per_side']:.3f}% | {all_m['events']} | "
            f"{non['events']} | {mean_text} | {pf} |"
        )
    delay_rows = report.get("delay_bootstrap", [])
    if delay_rows:
        lines += [
            "",
            "## Entry/exit delay: bootstrap intervals and fold stability",
            "",
            report.get("delay_bootstrap_method", "Exploratory block-bootstrap intervals; see JSON for full method."),
            "",
            "| H | Variant | Entry delay | Exit delay | N non-overlap | Mean net | 95% CI | Positive folds |",
            "|--:|:--|--:|--:|--:|--:|:--|--:|",
        ]
        for row in delay_rows:
            non = row["non_overlapping"]
            low = row.get("ci95_low_pct")
            high = row.get("ci95_high_pct")
            ci = f"[{low:.4f}%, {high:.4f}%]" if low is not None and high is not None else "n/a"
            lines.append(
                f"| {row['horizon_hours']}h | {row['variant']} | {row['entry_delay_bars']} | "
                f"{row['exit_delay_bars']} | {non['events']} | "
                f"{non['mean_net_return_pct']:.4f}% | {ci} | "
                f"{row['positive_folds']}/{row['folds_with_events']} |"
            )
    lines += ["", "## Limitations", ""]
    lines += [f"- {warning}" for warning in report["warnings"]]
    return "\n".join(lines) + "\n"


def main():
    report = run_sensitivity()
    DEFAULT_OUTPUT.mkdir(parents=True, exist_ok=True)
    json_path = DEFAULT_OUTPUT / "execution_friction_sensitivity_latest.json"
    md_path = DEFAULT_OUTPUT / "execution_friction_sensitivity_latest.md"
    json_path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps({
        "status": report["status"], "scenario_count": report["scenario_count"],
        "pairs": report["pair_status"], "json": str(json_path), "markdown": str(md_path),
        "trading_enabled": report["trading_enabled"], "execution_enabled": report["execution_enabled"],
    }, indent=2))


if __name__ == "__main__":
    main()
