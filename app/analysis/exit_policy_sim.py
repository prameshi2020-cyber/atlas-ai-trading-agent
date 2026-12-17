"""Standalone, strictly read-only offline Exit Policy Counterfactual Simulator
for ATLAS.

Replays intra-trade OHLC bars ``[entry_time, exit_time]`` for closed trades
(from offline ``BacktestEngine`` or read-only SQLite ``trade_journal``) to
evaluate capital-preservation exit overlays—Break-Even stops, ATR Trailing
stops, Time-Stops, and combined policies—against the exact unmodified
baseline.

Architecture & Causality Guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``,
  ``app.risk``, or ``app.strategy``, NEVER mutates databases or input
  files, and NEVER modifies ``backtest.py`` or ``strategy.py``.
- Strict causal entry ATR: ``entry_atr_pct`` is computed strictly on
  candles prior to ``entry_time`` (``timestamp < entry_time``).
- Conservative bar-by-bar replay (no intra-bar look-ahead):
  1. Existing stops armed on prior bars are checked FIRST (with gap-through
     fill at ``min(open, stop)`` for LONG and ``max(open, stop)`` for SHORT).
  2. Time-stop is checked at bar close.
  3. Break-even / trailing stop ratchets are updated at bar close and take
     effect strictly from the NEXT bar onward.
- Strict JSON serialization (``allow_nan=False`` compatible).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.excursion_audit import _simulate_backtest_trades_with_prices
from app.analysis.indicators import calculate_indicators
from app.analysis.meta_labeling import (
    FORBIDDEN_DB_SUFFIXES,
    TradeSource,
    _load_candles_from_history_files,
    _normalize_in_memory_candles,
    _parse_timestamp,
    _read_candles_by_symbol,
    _read_closed_trades,
    _to_float,
)
from app.analysis.regime import RegimeConfig, classify_regime

__all__ = [
    "DEFAULT_EXIT_POLICIES",
    "ExitPolicySpec",
    "build_exit_policy_sim_from_candles",
    "build_exit_policy_sim_from_db",
    "format_exit_policy_markdown",
    "main",
    "simulate_exit_policies",
]


@dataclass(frozen=True)
class ExitPolicySpec:
    """Declarative specification for a counterfactual exit overlay."""

    name: str
    be_trigger_atr: float | None = None
    trail_activation_atr: float | None = None
    trail_distance_atr: float | None = None
    time_stop_bars: int | None = None
    time_stop_only_if_negative: bool = False


DEFAULT_EXIT_POLICIES: tuple[ExitPolicySpec, ...] = (
    ExitPolicySpec(name="baseline"),
    ExitPolicySpec(name="breakeven_1.0_atr", be_trigger_atr=1.0),
    ExitPolicySpec(name="breakeven_1.5_atr", be_trigger_atr=1.5),
    ExitPolicySpec(
        name="trailing_1.5_after_1.0",
        trail_activation_atr=1.0,
        trail_distance_atr=1.5,
    ),
    ExitPolicySpec(
        name="trailing_1.0_after_1.5",
        trail_activation_atr=1.5,
        trail_distance_atr=1.0,
    ),
    ExitPolicySpec(name="time_stop_16_bars", time_stop_bars=16),
    ExitPolicySpec(
        name="time_stop_12_if_neg",
        time_stop_bars=12,
        time_stop_only_if_negative=True,
    ),
    ExitPolicySpec(
        name="combo_be1.0_trail1.2_ts16",
        be_trigger_atr=1.0,
        trail_activation_atr=1.5,
        trail_distance_atr=1.2,
        time_stop_bars=16,
    ),
)


def _prepare_trade_contexts(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    trades: Sequence[Mapping[str, Any]],
    *,
    default_notional: float = 10_000.0,
    regime_config: RegimeConfig | None = None,
) -> list[dict[str, Any]]:
    parsed: list[tuple[datetime, str, int, Mapping[str, Any]]] = []
    for idx, rec in enumerate(trades):
        entry_dt = _parse_timestamp(rec.get("entry_time"))
        if entry_dt is None:
            continue
        sym = str(rec.get("symbol") or "").strip().upper()
        parsed.append((entry_dt, sym, idx, rec))
    parsed.sort(key=lambda item: (item[0], item[1], item[2]))

    contexts: list[dict[str, Any]] = []
    for entry_dt, _, _, rec in parsed:
        symbol = str(rec.get("symbol") or "").strip().upper()
        side = str(rec.get("side") or "").strip().upper()
        exit_dt = _parse_timestamp(rec.get("exit_time"))
        pnl = _to_float(rec.get("pnl"))
        fee = _to_float(rec.get("fee")) or 0.0
        exit_reason = str(rec.get("exit_reason") or "unknown").strip().lower()

        if side not in ("LONG", "SHORT") or exit_dt is None or pnl is None:
            continue
        if exit_dt < entry_dt:
            continue

        candles_df = candles_by_symbol.get(symbol)
        if candles_df is None or candles_df.empty:
            continue

        prefix = candles_df[candles_df["timestamp"] < entry_dt]
        if prefix.empty:
            continue

        try:
            ind_df = calculate_indicators(prefix.copy())
            snapshot = classify_regime(ind_df, config=regime_config)
        except (ValueError, TypeError, KeyError):
            continue

        entry_atr_pct = float(snapshot.atr_pct)
        if not math.isfinite(entry_atr_pct) or entry_atr_pct <= 1e-9:
            continue

        window = candles_df[
            (candles_df["timestamp"] >= entry_dt)
            & (candles_df["timestamp"] <= exit_dt)
        ].reset_index(drop=True)
        if window.empty:
            continue

        entry_price = _to_float(rec.get("entry_price"))
        if entry_price is None or entry_price <= 0.0:
            entry_price = float(window.iloc[0]["close"])

        exit_price = _to_float(rec.get("exit_price"))
        if exit_price is None or exit_price <= 0.0:
            exit_price = float(window.iloc[-1]["close"])

        qty = _to_float(rec.get("quantity"))
        pnl_pct = _to_float(rec.get("pnl_pct"))
        if qty is not None and qty > 0.0:
            notional = float(qty * entry_price)
        elif pnl_pct is not None and abs(pnl_pct) > 1e-9:
            notional = float(abs(pnl / (pnl_pct / 100.0)))
        else:
            notional = float(default_notional)

        contexts.append(
            {
                "symbol": symbol,
                "side": side,
                "regime": str(snapshot.regime),
                "entry_time": entry_dt.isoformat(),
                "exit_time": exit_dt.isoformat(),
                "entry_price": float(entry_price),
                "exit_price": float(exit_price),
                "entry_atr_pct": entry_atr_pct,
                "atr_abs": float(entry_price * (entry_atr_pct / 100.0)),
                "notional": notional,
                "baseline_pnl": float(pnl),
                "fee": float(fee),
                "baseline_exit_reason": exit_reason,
                "window": window,
            }
        )
    return contexts


def _replay_single_trade(
    ctx: Mapping[str, Any],
    policy: ExitPolicySpec,
    *,
    exit_slippage_pct: float = 0.05,
) -> dict[str, Any]:
    window: pd.DataFrame = ctx["window"]
    n_bars = int(len(window))
    is_baseline = (
        policy.be_trigger_atr is None
        and policy.trail_activation_atr is None
        and policy.time_stop_bars is None
    )
    if is_baseline or n_bars == 0:
        return {
            "symbol": ctx["symbol"],
            "side": ctx["side"],
            "regime": ctx["regime"],
            "entry_time": ctx["entry_time"],
            "pnl": float(ctx["baseline_pnl"]),
            "fee": float(ctx["fee"]),
            "holding_bars": n_bars,
            "exit_reason": ctx["baseline_exit_reason"],
            "modified": False,
        }

    side: str = ctx["side"]
    entry_price = float(ctx["entry_price"])
    atr_abs = float(ctx["atr_abs"])
    notional = float(ctx["notional"])
    fee = float(ctx["fee"])
    slip_rate = float(exit_slippage_pct) / 100.0

    opens = window["open"].to_numpy(dtype=float)
    highs = window["high"].to_numpy(dtype=float)
    lows = window["low"].to_numpy(dtype=float)
    closes = window["close"].to_numpy(dtype=float)

    active_stop: float | None = None
    active_stop_reason: str | None = None
    peak_fav = entry_price

    triggered_price: float | None = None
    triggered_reason: str | None = None
    triggered_bars = n_bars

    for idx in range(n_bars):
        o = float(opens[idx])
        h = float(highs[idx])
        l = float(lows[idx])
        c = float(closes[idx])

        # 1. Check stop armed strictly on prior bars (conservative gap fill)
        if active_stop is not None:
            if side == "LONG" and l <= active_stop:
                triggered_price = min(o, active_stop)
                triggered_reason = active_stop_reason or "overlay_stop"
                triggered_bars = idx + 1
                break
            if side == "SHORT" and h >= active_stop:
                triggered_price = max(o, active_stop)
                triggered_reason = active_stop_reason or "overlay_stop"
                triggered_bars = idx + 1
                break

        # 2. Check time-stop at bar close (only if strictly earlier than baseline exit)
        if (
            policy.time_stop_bars is not None
            and (idx + 1) >= policy.time_stop_bars
            and idx < n_bars - 1
        ):
            unrealized = (c - entry_price) if side == "LONG" else (entry_price - c)
            if (not policy.time_stop_only_if_negative) or (unrealized <= 0.0):
                triggered_price = c
                triggered_reason = "time_stop"
                triggered_bars = idx + 1
                break

        # 3. Update favorable excursion & arm/ratchet stop for NEXT bar only
        if side == "LONG":
            peak_fav = max(peak_fav, h)
            peak_mfe_atr = (peak_fav - entry_price) / atr_abs
        else:
            peak_fav = min(peak_fav, l)
            peak_mfe_atr = (entry_price - peak_fav) / atr_abs

        if policy.be_trigger_atr is not None and peak_mfe_atr >= policy.be_trigger_atr:
            cand_be = entry_price
            if active_stop is None:
                active_stop = cand_be
                active_stop_reason = "breakeven_stop"
            elif side == "LONG" and cand_be > active_stop:
                active_stop = cand_be
                active_stop_reason = "breakeven_stop"
            elif side == "SHORT" and cand_be < active_stop:
                active_stop = cand_be
                active_stop_reason = "breakeven_stop"

        if (
            policy.trail_activation_atr is not None
            and policy.trail_distance_atr is not None
            and peak_mfe_atr >= policy.trail_activation_atr
        ):
            if side == "LONG":
                cand_trail = peak_fav - (policy.trail_distance_atr * atr_abs)
                if active_stop is None or cand_trail > active_stop:
                    active_stop = cand_trail
                    active_stop_reason = "trailing_stop"
            else:
                cand_trail = peak_fav + (policy.trail_distance_atr * atr_abs)
                if active_stop is None or cand_trail < active_stop:
                    active_stop = cand_trail
                    active_stop_reason = "trailing_stop"

    if triggered_price is None or triggered_reason is None:
        return {
            "symbol": ctx["symbol"],
            "side": side,
            "regime": ctx["regime"],
            "entry_time": ctx["entry_time"],
            "pnl": float(ctx["baseline_pnl"]),
            "fee": fee,
            "holding_bars": n_bars,
            "exit_reason": ctx["baseline_exit_reason"],
            "modified": False,
        }

    # Conservative exit slippage + full round-trip fee
    if side == "LONG":
        exec_exit = triggered_price * (1.0 - slip_rate)
        raw_ret = (exec_exit - entry_price) / entry_price
    else:
        exec_exit = triggered_price * (1.0 + slip_rate)
        raw_ret = (entry_price - exec_exit) / entry_price

    sim_pnl = float((notional * raw_ret) - fee)
    return {
        "symbol": ctx["symbol"],
        "side": side,
        "regime": ctx["regime"],
        "entry_time": ctx["entry_time"],
        "pnl": sim_pnl,
        "fee": fee,
        "holding_bars": int(triggered_bars),
        "exit_reason": triggered_reason,
        "modified": True,
    }


def _compute_sequence_max_drawdown_pct(
    pnls: Sequence[float],
    *,
    initial_capital: float,
) -> float:
    if not pnls or initial_capital <= 0.0:
        return 0.0
    equity = float(initial_capital)
    peak = equity
    max_dd = 0.0
    for pnl in pnls:
        equity += float(pnl)
        if equity > peak:
            peak = equity
        if peak > 1e-12:
            dd = ((peak - equity) / peak) * 100.0
            if dd > max_dd:
                max_dd = dd
    return float(max_dd)


def _summarize_policy_results(
    policy: ExitPolicySpec,
    outcomes: Sequence[Mapping[str, Any]],
    *,
    baseline_total_pnl: float,
    baseline_max_dd_pct: float,
    initial_capital: float,
) -> dict[str, Any]:
    count = len(outcomes)
    if count == 0:
        return {
            "policy": policy.name,
            "trades": 0,
            "modified_trades": 0,
            "modified_pct": 0.0,
            "wins": 0,
            "win_rate": None,
            "profit_factor": None,
            "avg_holding_bars": None,
            "total_pnl": 0.0,
            "avg_pnl": None,
            "pnl_delta_vs_baseline": 0.0,
            "max_drawdown_pct": 0.0,
            "dd_delta_vs_baseline": 0.0,
            "exit_reason_counts": {},
            "verdict": "INSUFFICIENT_DATA",
        }

    pnls = [float(r["pnl"]) for r in outcomes]
    wins = sum(1 for p in pnls if p > 0.0)
    gross_profit = float(sum(p for p in pnls if p > 0.0))
    gross_loss = float(sum(abs(p) for p in pnls if p <= 0.0))
    profit_factor: float | None = (
        float(gross_profit / gross_loss) if gross_loss > 1e-12 else None
    )
    total_pnl = float(sum(pnls))
    modified_count = sum(1 for r in outcomes if bool(r["modified"]))
    max_dd = _compute_sequence_max_drawdown_pct(pnls, initial_capital=initial_capital)

    reason_counts: dict[str, int] = {}
    for r in outcomes:
        reason = str(r["exit_reason"])
        reason_counts[reason] = reason_counts.get(reason, 0) + 1

    pnl_delta = float(total_pnl - baseline_total_pnl)
    dd_delta = float(max_dd - baseline_max_dd_pct)

    if policy.name == "baseline":
        verdict = "BASELINE"
    elif pnl_delta > 1e-6 and dd_delta <= 1e-6:
        verdict = "DOMINATES_BASELINE"
    elif pnl_delta > 1e-6:
        verdict = "HIGHER_PNL_HIGHER_DD"
    elif dd_delta < -1e-6:
        verdict = "LOWER_DD_LOWER_PNL"
    else:
        verdict = "WORSE_OR_NEUTRAL"

    return {
        "policy": policy.name,
        "trades": count,
        "modified_trades": modified_count,
        "modified_pct": float(modified_count / count),
        "wins": wins,
        "win_rate": float(wins / count),
        "profit_factor": profit_factor,
        "avg_holding_bars": float(np.mean([float(r["holding_bars"]) for r in outcomes])),
        "total_pnl": total_pnl,
        "avg_pnl": float(total_pnl / count),
        "pnl_delta_vs_baseline": pnl_delta,
        "max_drawdown_pct": max_dd,
        "dd_delta_vs_baseline": dd_delta,
        "exit_reason_counts": dict(sorted(reason_counts.items())),
        "verdict": verdict,
    }


def simulate_exit_policies(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    trades: Sequence[Mapping[str, Any]],
    *,
    policies: Sequence[ExitPolicySpec] = DEFAULT_EXIT_POLICIES,
    initial_capital: float = 10_000.0,
    exit_slippage_pct: float = 0.05,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Run deterministic counterfactual exit policy comparisons on closed trades."""
    if initial_capital <= 0.0 or not math.isfinite(initial_capital):
        raise ValueError("initial_capital must be finite and > 0")
    if not policies:
        raise ValueError("policies cannot be empty")

    contexts = _prepare_trade_contexts(
        candles_by_symbol,
        trades,
        default_notional=initial_capital,
        regime_config=regime_config,
    )

    baseline_spec = ExitPolicySpec(name="baseline")
    baseline_outcomes = [
        _replay_single_trade(ctx, baseline_spec, exit_slippage_pct=exit_slippage_pct)
        for ctx in contexts
    ]
    baseline_pnls = [float(r["pnl"]) for r in baseline_outcomes]
    baseline_total_pnl = float(sum(baseline_pnls))
    baseline_max_dd = _compute_sequence_max_drawdown_pct(
        baseline_pnls, initial_capital=initial_capital
    )

    policy_summaries: list[dict[str, Any]] = []
    outcomes_by_policy: dict[str, list[dict[str, Any]]] = {}

    for spec in policies:
        if spec.name == "baseline":
            outcomes = baseline_outcomes
        else:
            outcomes = [
                _replay_single_trade(ctx, spec, exit_slippage_pct=exit_slippage_pct)
                for ctx in contexts
            ]
        outcomes_by_policy[spec.name] = outcomes
        policy_summaries.append(
            _summarize_policy_results(
                spec,
                outcomes,
                baseline_total_pnl=baseline_total_pnl,
                baseline_max_dd_pct=baseline_max_dd,
                initial_capital=initial_capital,
            )
        )

    policy_summaries.sort(
        key=lambda item: (-float(item["total_pnl"]), float(item["max_drawdown_pct"]), item["policy"])
    )

    # Identify best non-baseline policy and summarize intercepted trades
    non_base = [p for p in policy_summaries if p["policy"] != "baseline"]
    best_overlay = non_base[0] if non_base else None
    intercept_summary: dict[str, Any] | None = None
    if best_overlay is not None and contexts:
        best_name = best_overlay["policy"]
        best_outcomes = outcomes_by_policy[best_name]
        by_trigger: dict[str, list[tuple[float, float]]] = {}
        for ctx, sim in zip(contexts, best_outcomes):
            if not sim["modified"]:
                continue
            by_trigger.setdefault(str(sim["exit_reason"]), []).append(
                (float(ctx["baseline_pnl"]), float(sim["pnl"]))
            )
        trigger_rows = []
        for reason in sorted(by_trigger):
            pairs = by_trigger[reason]
            base_sum = float(sum(p[0] for p in pairs))
            sim_sum = float(sum(p[1] for p in pairs))
            trigger_rows.append(
                {
                    "trigger": reason,
                    "trades": len(pairs),
                    "baseline_pnl": base_sum,
                    "simulated_pnl": sim_sum,
                    "pnl_saved": float(sim_sum - base_sum),
                }
            )
        intercept_summary = {
            "policy": best_name,
            "triggers": trigger_rows,
        }

    return {
        "analyzed_trades": len(contexts),
        "initial_capital": float(initial_capital),
        "exit_slippage_pct": float(exit_slippage_pct),
        "baseline_total_pnl": baseline_total_pnl,
        "baseline_max_drawdown_pct": baseline_max_dd,
        "best_overlay_policy": best_overlay["policy"] if best_overlay is not None else None,
        "policies": policy_summaries,
        "best_overlay_intercepts": intercept_summary,
    }


def build_exit_policy_sim_from_candles(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    timeframe: str = "1h",
    policies: Sequence[ExitPolicySpec] = DEFAULT_EXIT_POLICIES,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    normalized = _normalize_in_memory_candles(candles_by_symbol)
    trades = _simulate_backtest_trades_with_prices(
        normalized,
        initial_capital=initial_capital,
        fee_pct=fee_pct,
        slippage_pct=slippage_pct,
    )
    sim = simulate_exit_policies(
        normalized,
        trades,
        policies=policies,
        initial_capital=initial_capital,
        exit_slippage_pct=slippage_pct,
        regime_config=regime_config,
    )
    return {
        "advisory_only": True,
        "execution_authority": "none",
        "timeframe": timeframe,
        "trade_source": "backtest",
        "candle_counts": {k: int(len(v)) for k, v in sorted(normalized.items())},
        "total_candidate_trades": len(trades),
        **sim,
    }


def build_exit_policy_sim_from_db(
    db_path: str | Path | None = "data/atlas.db",
    *,
    timeframe: str = "5m",
    trade_source: TradeSource = "backtest",
    history_files: Sequence[str | Path] | None = None,
    policies: Sequence[ExitPolicySpec] = DEFAULT_EXIT_POLICIES,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    if trade_source not in ("journal", "backtest", "combined"):
        raise ValueError("trade_source must be 'journal', 'backtest', or 'combined'")

    use_files = history_files is not None and len(history_files) > 0
    needs_db = (trade_source in ("journal", "combined")) or (not use_files)

    path: Path | None = Path(db_path) if db_path is not None else None
    if needs_db:
        if path is None:
            raise ValueError("db_path is required when history_files is omitted or journal is read")
        if not path.exists():
            raise FileNotFoundError(f"Database not found: {path}")

    if use_files:
        assert history_files is not None
        candles = _load_candles_from_history_files(history_files)
    else:
        assert path is not None
        candles = _read_candles_by_symbol(path, timeframe=timeframe)

    trades: list[dict[str, Any]] = []
    if trade_source in ("journal", "combined"):
        assert path is not None
        trades.extend(_read_closed_trades(path))
    if trade_source in ("backtest", "combined"):
        trades.extend(
            _simulate_backtest_trades_with_prices(
                candles,
                initial_capital=initial_capital,
                fee_pct=fee_pct,
                slippage_pct=slippage_pct,
            )
        )

    sim = simulate_exit_policies(
        candles,
        trades,
        policies=policies,
        initial_capital=initial_capital,
        exit_slippage_pct=slippage_pct,
        regime_config=regime_config,
    )
    return {
        "advisory_only": True,
        "execution_authority": "none",
        "timeframe": timeframe,
        "trade_source": trade_source,
        "candle_counts": {k: int(len(v)) for k, v in sorted(candles.items())},
        "total_candidate_trades": len(trades),
        **sim,
    }


def _fmt_pct(val: Any) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val) * 100.0:.1f}%"
    return "n/a"


def _fmt_num(val: Any, digits: int = 2) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.{digits}f}"
    return "n/a"


def _fmt_signed(val: Any, digits: int = 2) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):+.{digits}f}"
    return "n/a"


def format_exit_policy_markdown(report: Mapping[str, Any]) -> str:
    candles = report.get("candle_counts") or {}
    candle_str = ", ".join(f"{k}={v}" for k, v in sorted(candles.items())) or "none"

    lines = [
        "# ATLAS Offline Exit Policy Counterfactual Simulation",
        "",
        f"Timeframe: `{report['timeframe']}` | Source: `{report['trade_source']}` | "
        f"Analyzed Trades: **{report['analyzed_trades']}** / {report['total_candidate_trades']} | "
        f"Candles: `{candle_str}`",
        "",
        "> Strictly read-only counterfactual simulation (`execution_authority: none`). "
        "Conservative bar-by-bar replay (no intra-bar look-ahead); no orders are issued and "
        "no strategy/backtest/risk files are modified.",
        "",
        "## 1. Exit Policy Leaderboard (Sorted by Total PnL)",
        "",
        "| Policy | Modified % | Win Rate | Profit Factor | Avg Hold | Total PnL | PnL vs Base | Max DD % | DD vs Base | Verdict |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for row in report.get("policies") or []:
        lines.append(
            f"| `{row['policy']}` | {_fmt_pct(row['modified_pct'])} | {_fmt_pct(row['win_rate'])} | "
            f"{_fmt_num(row['profit_factor'])} | {_fmt_num(row['avg_holding_bars'], 1)} | "
            f"{_fmt_num(row['total_pnl'])} | {_fmt_signed(row['pnl_delta_vs_baseline'])} | "
            f"{_fmt_num(row['max_drawdown_pct'], 1)}% | {_fmt_signed(row['dd_delta_vs_baseline'], 1)}% | "
            f"**{row['verdict']}** |"
        )

    intercepts = report.get("best_overlay_intercepts")
    lines.extend(
        [
            "",
            "## 2. Top Overlay Intercept Breakdown",
            "",
        ]
    )
    if intercepts and intercepts.get("triggers"):
        lines.append(f"- Top Overlay Policy: **`{intercepts['policy']}`**")
        lines.append("")
        lines.append("| Trigger Reason | Intercepted Trades | Baseline PnL | Simulated PnL | Net PnL Saved |")
        lines.append("| :--- | ---: | ---: | ---: | ---: |")
        for tr in intercepts["triggers"]:
            lines.append(
                f"| `{tr['trigger']}` | {tr['trades']} | {_fmt_num(tr['baseline_pnl'])} | "
                f"{_fmt_num(tr['simulated_pnl'])} | {_fmt_signed(tr['pnl_saved'])} |"
            )
    else:
        lines.append("No trades were intercepted by the top overlay policy.")

    lines.append("")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.exit_policy_sim",
        description="ATLAS strictly read-only offline Exit Policy Counterfactual Simulator.",
    )
    parser.add_argument("--db", default="data/atlas.db", help="Path to SQLite DB (read-only).")
    parser.add_argument("--history-files", nargs="+", default=None, help="Optional CSV/JSON OHLCV files.")
    parser.add_argument("--timeframe", default="5m", help="Timeframe label (default: 5m).")
    parser.add_argument(
        "--source",
        choices=("journal", "backtest", "combined"),
        default=None,
        help="Trade source (defaults to backtest).",
    )
    parser.add_argument("--initial-capital", type=float, default=10_000.0, help="Initial capital for DD calculation.")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format.")
    parser.add_argument("--output", default=None, help="Optional output file (.md or .json); refuses DB suffixes.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    effective_source: TradeSource = args.source if args.source is not None else "backtest"
    report = build_exit_policy_sim_from_db(
        db_path=args.db,
        timeframe=args.timeframe,
        trade_source=effective_source,
        history_files=args.history_files,
        initial_capital=args.initial_capital,
    )
    rendered = (
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json"
        else format_exit_policy_markdown(report)
    )
    if args.output:
        out_path = Path(args.output)
        if out_path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
            raise ValueError(f"refusing to write exit policy sim into database path: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
