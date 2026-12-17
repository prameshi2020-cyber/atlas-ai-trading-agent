"""Standalone, strictly read-only offline Capital Preservation Research
Scorecard for ATLAS.

Combines three validated offline research layers on a single aligned
Out-of-Sample (OOS) trade set:
1. Causal Walk-Forward Meta-Labeling (``meta_labeling.py``) with OOF Platt
   probability calibration.
2. Conservative bar-by-bar Exit Policy Counterfactual Replay
   (``exit_policy_sim.py``), defaulting to ``time_stop_12_if_neg``.
3. Deterministic Monte Carlo (both ``permutation`` and ``block_bootstrap``)
   and Fee-Multiplier Friction Stress Testing (``1.0x``..``3.0x``).

Evaluates four side-by-side cohorts:
- ``baseline_oos``: all OOS trades, unmodified exits
- ``baseline_plus_exit``: all OOS trades + exit overlay
- ``filtered_oos``: Meta-Labeling accepted OOS trades, unmodified exits
- ``filtered_plus_exit``: Meta-Labeling accepted OOS trades + exit overlay

Architecture & Safety Guarantees:
- Strictly advisory and read-only (``advisory_only: True``,
  ``execution_authority: "none"``).
- NEVER imports ``app.trading``, ``app.risk``, ``app.strategy``, or any
  network library.
- NEVER mutates databases, input files, or protected strategy/backtest code.
- Strict JSON serialization (``allow_nan=False`` compatible).
"""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Mapping, Sequence
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.excursion_audit import _simulate_backtest_trades_with_prices
from app.analysis.exit_policy_sim import (
    ExitPolicySpec,
    _compute_sequence_max_drawdown_pct,
    _prepare_trade_contexts,
    _replay_single_trade,
)
from app.analysis.meta_labeling import (
    FORBIDDEN_DB_SUFFIXES,
    TradeSource,
    _load_candles_from_history_files,
    _normalize_in_memory_candles,
    _parse_timestamp,
    _read_candles_by_symbol,
    _read_closed_trades,
    build_meta_labeling_report_from_candles,
    build_meta_labeling_report_from_db,
)
from app.analysis.regime import RegimeConfig

__all__ = [
    "DEFAULT_EXIT_OVERLAY",
    "DEFAULT_FEE_MULTIPLIERS",
    "build_research_scorecard_from_candles",
    "build_research_scorecard_from_db",
    "evaluate_cohort_stress",
    "evaluate_readiness_gate",
    "format_research_scorecard_markdown",
    "main",
]

DEFAULT_EXIT_OVERLAY = ExitPolicySpec(
    name="time_stop_12_if_neg",
    time_stop_bars=12,
    time_stop_only_if_negative=True,
)
DEFAULT_FEE_MULTIPLIERS: tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)


def _max_losing_streak_seq(pnls: Sequence[float]) -> int:
    cur = 0
    best = 0
    for p in pnls:
        if p <= 0.0:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best


def _run_vectorized_mc(
    pnls: Sequence[float],
    *,
    method: str,
    initial_capital: float,
    n_simulations: int,
    block_size: int,
    seed: int,
    ruin_floor_pct: float = 50.0,
) -> dict[str, Any]:
    n_trades = len(pnls)
    if n_trades < 2:
        return {
            "status": "insufficient_trades",
            "method": method,
            "simulations": n_simulations,
            "final_equity_p05": None,
            "final_equity_median": None,
            "final_equity_p95": None,
            "max_dd_median": None,
            "max_dd_p95": None,
            "max_dd_p99": None,
            "max_dd_worst": None,
            "losing_streak_p95": None,
            "risk_of_ruin_pct": None,
            "prob_profitable": None,
            "risk_of_dd_10": None,
            "risk_of_dd_20": None,
            "risk_of_dd_30": None,
        }

    rng = np.random.default_rng(seed)
    arr = np.asarray(pnls, dtype=float)

    if method == "permutation":
        idx = np.argsort(rng.random((n_simulations, n_trades)), axis=1)
        paths = arr[idx]
    elif method == "block_bootstrap":
        b = max(1, min(int(block_size), n_trades))
        n_blocks = int(math.ceil(n_trades / b))
        max_start = n_trades - b
        starts = rng.integers(0, max_start + 1, size=(n_simulations, n_blocks))
        offsets = np.arange(b, dtype=np.int64)
        idx = (starts[:, :, None] + offsets[None, None, :]).reshape(n_simulations, n_blocks * b)[
            :, :n_trades
        ]
        paths = arr[idx]
    else:
        raise ValueError(f"unsupported Monte Carlo method: {method}")

    equities = initial_capital + np.cumsum(paths, axis=1)
    start_col = np.full((n_simulations, 1), initial_capital, dtype=float)
    eq_full = np.concatenate([start_col, equities], axis=1)
    running_peak = np.maximum.accumulate(eq_full, axis=1)
    dd_matrix = np.where(
        running_peak > 1e-12,
        ((running_peak - eq_full) / running_peak) * 100.0,
        0.0,
    )
    max_dd = np.max(dd_matrix, axis=1)
    final_eq = equities[:, -1]
    min_eq = np.min(eq_full, axis=1)

    cur_streak = np.zeros(n_simulations, dtype=np.int32)
    max_streak = np.zeros(n_simulations, dtype=np.int32)
    for col in range(n_trades):
        is_loss = paths[:, col] <= 0.0
        cur_streak = np.where(is_loss, cur_streak + 1, 0)
        max_streak = np.maximum(max_streak, cur_streak)

    ruin_floor = initial_capital * (ruin_floor_pct / 100.0)
    return {
        "status": "ok",
        "method": method,
        "simulations": int(n_simulations),
        "final_equity_p05": float(np.percentile(final_eq, 5)),
        "final_equity_median": float(np.percentile(final_eq, 50)),
        "final_equity_p95": float(np.percentile(final_eq, 95)),
        "max_dd_median": float(np.percentile(max_dd, 50)),
        "max_dd_p95": float(np.percentile(max_dd, 95)),
        "max_dd_p99": float(np.percentile(max_dd, 99)),
        "max_dd_worst": float(np.max(max_dd)),
        "losing_streak_p95": float(np.percentile(max_streak, 95)),
        "risk_of_ruin_pct": float(np.mean(min_eq <= ruin_floor)),
        "prob_profitable": float(np.mean(final_eq > initial_capital)),
        "risk_of_dd_10": float(np.mean(max_dd >= 10.0)),
        "risk_of_dd_20": float(np.mean(max_dd >= 20.0)),
        "risk_of_dd_30": float(np.mean(max_dd >= 30.0)),
    }


def evaluate_readiness_gate(
    cohort_summary: Mapping[str, Any],
    *,
    min_trades: int = 30,
    max_boot_p95_dd_pct: float = 30.0,
) -> dict[str, Any]:
    """Evaluate strictly advisory capital-preservation readiness gates."""
    trades = int(cohort_summary.get("trades") or 0)
    total_pnl = float(cohort_summary.get("total_pnl") or 0.0)
    boot = cohort_summary.get("bootstrap_mc") or {}
    friction = cohort_summary.get("friction_matrix") or []

    survives_2x = any(
        math.isclose(float(r["fee_multiplier"]), 2.0, abs_tol=1e-9)
        and bool(r["survives_positive_pnl"])
        for r in friction
    )
    boot_ok = boot.get("status") == "ok"
    zero_ruin = bool(boot_ok and float(boot["risk_of_ruin_pct"]) <= 1e-12)
    controlled_dd = bool(boot_ok and float(boot["max_dd_p95"]) <= max_boot_p95_dd_pct)

    checks = {
        "positive_net_pnl": total_pnl > 0.0,
        "survives_2x_fees": survives_2x,
        "zero_bootstrap_ruin": zero_ruin,
        "controlled_tail_dd": controlled_dd,
        "adequate_sample_size": trades >= min_trades,
    }
    core_passed = (
        checks["positive_net_pnl"]
        and checks["survives_2x_fees"]
        and checks["zero_bootstrap_ruin"]
        and checks["controlled_tail_dd"]
    )
    if core_passed and checks["adequate_sample_size"]:
        status = "READY_FOR_PAPER_REVIEW"
    elif core_passed:
        status = "PROMISING_NEEDS_MORE_DATA"
    else:
        status = "NOT_READY"

    return {
        "status": status,
        "passed_checks": int(sum(1 for v in checks.values() if v)),
        "total_checks": len(checks),
        "min_trades_required": int(min_trades),
        "max_boot_p95_dd_pct": float(max_boot_p95_dd_pct),
        "checks": checks,
    }


def evaluate_cohort_stress(
    name: str,
    outcomes: Sequence[Mapping[str, Any]],
    *,
    initial_capital: float = 10_000.0,
    n_simulations: int = 2_000,
    block_size: int = 3,
    seed: int = 42,
    fee_multipliers: Sequence[float] = DEFAULT_FEE_MULTIPLIERS,
    min_trades_for_gate: int = 30,
) -> dict[str, Any]:
    """Compute historical, Monte Carlo (permutation + bootstrap), friction, and gate metrics."""
    count = len(outcomes)
    pnls = [float(r["pnl"]) for r in outcomes]
    fees = [float(r.get("fee", 0.0)) for r in outcomes]

    if count == 0:
        hist = {
            "trades": 0,
            "modified_trades": 0,
            "wins": 0,
            "win_rate": None,
            "total_pnl": 0.0,
            "total_fee": 0.0,
            "avg_pnl": None,
            "profit_factor": None,
            "avg_holding_bars": None,
            "max_drawdown_pct": 0.0,
            "max_losing_streak": 0,
            "final_equity": float(initial_capital),
        }
    else:
        wins = sum(1 for p in pnls if p > 0.0)
        gross_profit = float(sum(p for p in pnls if p > 0.0))
        gross_loss = float(sum(abs(p) for p in pnls if p <= 0.0))
        pf: float | None = float(gross_profit / gross_loss) if gross_loss > 1e-12 else None
        total_pnl = float(sum(pnls))
        total_fee = float(sum(fees))
        hist = {
            "trades": count,
            "modified_trades": sum(1 for r in outcomes if bool(r.get("modified"))),
            "wins": wins,
            "win_rate": float(wins / count),
            "total_pnl": total_pnl,
            "total_fee": total_fee,
            "avg_pnl": float(total_pnl / count),
            "profit_factor": pf,
            "avg_holding_bars": float(np.mean([float(r.get("holding_bars", 0)) for r in outcomes])),
            "max_drawdown_pct": _compute_sequence_max_drawdown_pct(
                pnls, initial_capital=initial_capital
            ),
            "max_losing_streak": _max_losing_streak_seq(pnls),
            "final_equity": float(initial_capital + total_pnl),
        }

    perm_mc = _run_vectorized_mc(
        pnls,
        method="permutation",
        initial_capital=initial_capital,
        n_simulations=n_simulations,
        block_size=block_size,
        seed=seed,
    )
    boot_mc = _run_vectorized_mc(
        pnls,
        method="block_bootstrap",
        initial_capital=initial_capital,
        n_simulations=n_simulations,
        block_size=block_size,
        seed=seed,
    )

    friction_rows: list[dict[str, Any]] = []
    max_surviving_mult = 0.0
    for mult in fee_multipliers:
        m = float(mult)
        extra_drag = float(sum((m - 1.0) * f for f in fees))
        adj_pnls = [p - (m - 1.0) * f for p, f in zip(pnls, fees)]
        adj_total = float(sum(adj_pnls))
        adj_dd = _compute_sequence_max_drawdown_pct(adj_pnls, initial_capital=initial_capital)
        survives = bool(count > 0 and adj_total > 0.0)
        if survives and m > max_surviving_mult:
            max_surviving_mult = m
        friction_rows.append(
            {
                "fee_multiplier": m,
                "extra_fee_drag": extra_drag,
                "total_pnl": adj_total,
                "avg_pnl": float(adj_total / count) if count > 0 else None,
                "max_drawdown_pct": adj_dd,
                "survives_positive_pnl": survives,
            }
        )

    summary: dict[str, Any] = {
        "cohort": name,
        **hist,
        "permutation_mc": perm_mc,
        "bootstrap_mc": boot_mc,
        "friction_matrix": friction_rows,
        "max_surviving_fee_multiplier": float(max_surviving_mult),
    }
    summary["readiness_gate"] = evaluate_readiness_gate(
        summary,
        min_trades=min_trades_for_gate,
    )
    return summary


def _match_oos_predictions_to_trades(
    predictions: Sequence[Mapping[str, Any]],
    candidate_trades: Sequence[Mapping[str, Any]],
) -> list[tuple[Mapping[str, Any], dict[str, Any]]]:
    buckets: dict[tuple[str, str, str], deque[dict[str, Any]]] = {}
    for rec in candidate_trades:
        dt = _parse_timestamp(rec.get("entry_time"))
        if dt is None:
            continue
        sym = str(rec.get("symbol") or "").strip().upper()
        side = str(rec.get("side") or "").strip().upper()
        key = (sym, side, dt.isoformat())
        buckets.setdefault(key, deque()).append(dict(rec))

    matched: list[tuple[Mapping[str, Any], dict[str, Any]]] = []
    for pred in predictions:
        dt = _parse_timestamp(pred.get("entry_time"))
        if dt is None:
            continue
        sym = str(pred.get("symbol") or "").strip().upper()
        side = str(pred.get("side") or "").strip().upper()
        key = (sym, side, dt.isoformat())
        q = buckets.get(key)
        if q:
            matched.append((pred, q.popleft()))
    return matched


def _assemble_scorecard(
    *,
    meta_report: Mapping[str, Any],
    candles_by_symbol: Mapping[str, pd.DataFrame],
    candidate_trades: Sequence[Mapping[str, Any]],
    exit_policy: ExitPolicySpec,
    initial_capital: float,
    exit_slippage_pct: float,
    n_simulations: int,
    block_size: int,
    seed: int,
    min_trades_for_gate: int,
    regime_config: RegimeConfig | None,
) -> dict[str, Any]:
    wf = meta_report.get("walk_forward") or {}
    predictions = list(wf.get("predictions") or [])
    matched_pairs = _match_oos_predictions_to_trades(predictions, candidate_trades)

    oos_trades = [trade for _, trade in matched_pairs]
    contexts = _prepare_trade_contexts(
        candles_by_symbol,
        oos_trades,
        default_notional=initial_capital,
        regime_config=regime_config,
    )

    # Map accepted flags by (symbol, side, entry_time) in chronological order
    accepted_queues: dict[tuple[str, str, str], deque[bool]] = {}
    for pred, _ in matched_pairs:
        dt = _parse_timestamp(pred.get("entry_time"))
        if dt is None:
            continue
        key = (
            str(pred.get("symbol") or "").strip().upper(),
            str(pred.get("side") or "").strip().upper(),
            dt.isoformat(),
        )
        accepted_queues.setdefault(key, deque()).append(bool(pred.get("accepted")))

    baseline_spec = ExitPolicySpec(name="baseline")
    base_all: list[dict[str, Any]] = []
    base_exit_all: list[dict[str, Any]] = []
    filt_all: list[dict[str, Any]] = []
    filt_exit_all: list[dict[str, Any]] = []

    for ctx in contexts:
        key = (ctx["symbol"], ctx["side"], ctx["entry_time"])
        q = accepted_queues.get(key)
        is_accepted = q.popleft() if q else False

        out_base = _replay_single_trade(ctx, baseline_spec, exit_slippage_pct=exit_slippage_pct)
        out_exit = _replay_single_trade(ctx, exit_policy, exit_slippage_pct=exit_slippage_pct)

        base_all.append(out_base)
        base_exit_all.append(out_exit)
        if is_accepted:
            filt_all.append(out_base)
            filt_exit_all.append(out_exit)

    cohorts = {
        "baseline_oos": evaluate_cohort_stress(
            "baseline_oos",
            base_all,
            initial_capital=initial_capital,
            n_simulations=n_simulations,
            block_size=block_size,
            seed=seed,
            min_trades_for_gate=min_trades_for_gate,
        ),
        "baseline_plus_exit": evaluate_cohort_stress(
            "baseline_plus_exit",
            base_exit_all,
            initial_capital=initial_capital,
            n_simulations=n_simulations,
            block_size=block_size,
            seed=seed,
            min_trades_for_gate=min_trades_for_gate,
        ),
        "filtered_oos": evaluate_cohort_stress(
            "filtered_oos",
            filt_all,
            initial_capital=initial_capital,
            n_simulations=n_simulations,
            block_size=block_size,
            seed=seed,
            min_trades_for_gate=min_trades_for_gate,
        ),
        "filtered_plus_exit": evaluate_cohort_stress(
            "filtered_plus_exit",
            filt_exit_all,
            initial_capital=initial_capital,
            n_simulations=n_simulations,
            block_size=block_size,
            seed=seed,
            min_trades_for_gate=min_trades_for_gate,
        ),
    }

    combined_pnl_delta_vs_base = float(
        cohorts["filtered_plus_exit"]["total_pnl"] - cohorts["baseline_oos"]["total_pnl"]
    )
    exit_overlay_delta_on_filtered = float(
        cohorts["filtered_plus_exit"]["total_pnl"] - cohorts["filtered_oos"]["total_pnl"]
    )

    return {
        "advisory_only": True,
        "execution_authority": "none",
        "timeframe": str(meta_report.get("timeframe") or "unknown"),
        "trade_source": str(meta_report.get("trade_source") or "backtest"),
        "candle_counts": dict(meta_report.get("candle_counts") or {}),
        "meta_labeling_threshold": float(wf.get("probability_threshold") or 0.0),
        "calibration": dict(wf.get("calibration") or {}),
        "exit_policy": exit_policy.name,
        "simulation_params": {
            "initial_capital": float(initial_capital),
            "simulations": int(n_simulations),
            "block_size": int(block_size),
            "seed": int(seed),
            "min_trades_for_gate": int(min_trades_for_gate),
        },
        "aligned_oos_trades": len(contexts),
        "cohorts": cohorts,
        "deltas": {
            "combined_vs_baseline_pnl": combined_pnl_delta_vs_base,
            "exit_overlay_on_filtered_pnl": exit_overlay_delta_on_filtered,
            "exit_overlay_on_baseline_pnl": float(
                cohorts["baseline_plus_exit"]["total_pnl"] - cohorts["baseline_oos"]["total_pnl"]
            ),
        },
    }


def build_research_scorecard_from_candles(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    timeframe: str = "1h",
    min_train_trades: int = 20,
    probability_threshold: float = 0.40,
    calibrate_probabilities: bool = True,
    exit_policy: ExitPolicySpec = DEFAULT_EXIT_OVERLAY,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    n_simulations: int = 2_000,
    block_size: int = 3,
    seed: int = 42,
    min_trades_for_gate: int = 30,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Pure in-memory, DB-free unified Capital Preservation Research Scorecard."""
    normalized = _normalize_in_memory_candles(candles_by_symbol)
    meta_report = build_meta_labeling_report_from_candles(
        normalized,
        timeframe=timeframe,
        min_train_trades=min_train_trades,
        probability_threshold=probability_threshold,
        calibrate_probabilities=calibrate_probabilities,
        regime_config=regime_config,
        backtest_initial_capital=initial_capital,
        backtest_fee_pct=fee_pct,
        backtest_slippage_pct=slippage_pct,
    )
    candidate_trades = _simulate_backtest_trades_with_prices(
        normalized,
        initial_capital=initial_capital,
        fee_pct=fee_pct,
        slippage_pct=slippage_pct,
    )
    return _assemble_scorecard(
        meta_report=meta_report,
        candles_by_symbol=normalized,
        candidate_trades=candidate_trades,
        exit_policy=exit_policy,
        initial_capital=initial_capital,
        exit_slippage_pct=slippage_pct,
        n_simulations=n_simulations,
        block_size=block_size,
        seed=seed,
        min_trades_for_gate=min_trades_for_gate,
        regime_config=regime_config,
    )


def build_research_scorecard_from_db(
    db_path: str | Path | None = "data/atlas.db",
    *,
    timeframe: str = "5m",
    trade_source: TradeSource = "backtest",
    history_files: Sequence[str | Path] | None = None,
    min_train_trades: int = 20,
    probability_threshold: float = 0.40,
    calibrate_probabilities: bool = True,
    exit_policy: ExitPolicySpec = DEFAULT_EXIT_OVERLAY,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    n_simulations: int = 2_000,
    block_size: int = 3,
    seed: int = 42,
    min_trades_for_gate: int = 30,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Strictly read-only offline Research Scorecard from files or SQLite."""
    meta_report = build_meta_labeling_report_from_db(
        db_path=db_path,
        timeframe=timeframe,
        trade_source=trade_source,
        history_files=history_files,
        min_train_trades=min_train_trades,
        probability_threshold=probability_threshold,
        calibrate_probabilities=calibrate_probabilities,
        regime_config=regime_config,
        backtest_initial_capital=initial_capital,
        backtest_fee_pct=fee_pct,
        backtest_slippage_pct=slippage_pct,
    )
    use_files = history_files is not None and len(history_files) > 0
    if use_files:
        assert history_files is not None
        candles = _load_candles_from_history_files(history_files)
    else:
        assert db_path is not None
        candles = _read_candles_by_symbol(Path(db_path), timeframe=timeframe)

    candidate_trades: list[dict[str, Any]] = []
    if trade_source in ("journal", "combined"):
        assert db_path is not None
        candidate_trades.extend(_read_closed_trades(Path(db_path)))
    if trade_source in ("backtest", "combined"):
        candidate_trades.extend(
            _simulate_backtest_trades_with_prices(
                candles,
                initial_capital=initial_capital,
                fee_pct=fee_pct,
                slippage_pct=slippage_pct,
            )
        )

    return _assemble_scorecard(
        meta_report=meta_report,
        candles_by_symbol=candles,
        candidate_trades=candidate_trades,
        exit_policy=exit_policy,
        initial_capital=initial_capital,
        exit_slippage_pct=slippage_pct,
        n_simulations=n_simulations,
        block_size=block_size,
        seed=seed,
        min_trades_for_gate=min_trades_for_gate,
        regime_config=regime_config,
    )


def _fmt_pct(val: Any) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val) * 100.0:.1f}%"
    return "n/a"


def _fmt_num(val: Any, digits: int = 2) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.{digits}f}"
    return "n/a"


def _fmt_dd(val: Any) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.1f}%"
    return "n/a"


def format_research_scorecard_markdown(report: Mapping[str, Any]) -> str:
    candles = report.get("candle_counts") or {}
    candle_str = ", ".join(f"{k}={v}" for k, v in sorted(candles.items())) or "none"
    params = report["simulation_params"]
    cohorts = report["cohorts"]
    deltas = report["deltas"]

    lines = [
        "# ATLAS Unified Capital Preservation Research Scorecard",
        "",
        f"Timeframe: `{report['timeframe']}` | Source: `{report['trade_source']}` | "
        f"Meta Threshold: `{report['meta_labeling_threshold']:.2f}` | "
        f"Exit Overlay: `{report['exit_policy']}` | "
        f"Aligned OOS Trades: **{report['aligned_oos_trades']}**",
        f"Candles: `{candle_str}` | MC: `{params['simulations']}` paths (`block={params['block_size']}`, `seed={params['seed']}`)",
        "",
        "> Strictly read-only offline research scorecard (`execution_authority: none`). "
        "No orders are issued and no risk, broker, backtest, or strategy files are modified.",
        "",
        "## 1. Combined 4-Cohort Capital Preservation Scorecard",
        "",
        "| Cohort | Trades | Mod | Win Rate | PF | Total PnL | Hist DD | Perm P95 DD | Boot P95 DD | Boot Ruin | Boot P(Profit) | Max Fee x | Readiness Gate |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]

    for key in ("baseline_oos", "baseline_plus_exit", "filtered_oos", "filtered_plus_exit"):
        c = cohorts[key]
        perm = c["permutation_mc"]
        boot = c["bootstrap_mc"]
        gate = c["readiness_gate"]
        max_fee = f"{c['max_surviving_fee_multiplier']:.1f}x" if c["max_surviving_fee_multiplier"] > 0 else "NO"
        lines.append(
            f"| `{key}` | {c['trades']} | {c['modified_trades']} | {_fmt_pct(c['win_rate'])} | "
            f"{_fmt_num(c['profit_factor'])} | {_fmt_num(c['total_pnl'])} | {_fmt_dd(c['max_drawdown_pct'])} | "
            f"{_fmt_dd(perm['max_dd_p95'])} | {_fmt_dd(boot['max_dd_p95'])} | "
            f"{_fmt_pct(boot['risk_of_ruin_pct'])} | {_fmt_pct(boot['prob_profitable'])} | "
            f"{max_fee} | **{gate['status']}** ({gate['passed_checks']}/{gate['total_checks']}) |"
        )

    lines.extend(
        [
            "",
            "## 2. Attribution & Readiness Gate Breakdown (`filtered_plus_exit`)",
            "",
            f"- Combined PnL Delta vs Baseline: **`{deltas['combined_vs_baseline_pnl']:+.2f}`**",
            f"- Exit Overlay (`{report['exit_policy']}`) Delta on Baseline OOS: **`{deltas['exit_overlay_on_baseline_pnl']:+.2f}`**",
            f"- Exit Overlay (`{report['exit_policy']}`) Delta on Filtered OOS: **`{deltas['exit_overlay_on_filtered_pnl']:+.2f}`**",
            "",
            "| Readiness Check | Result |",
            "| :--- | :---: |",
        ]
    )
    comb_gate = cohorts["filtered_plus_exit"]["readiness_gate"]
    for check_name, passed in comb_gate["checks"].items():
        lines.append(f"| `{check_name}` | **{'PASS' if passed else 'FAIL'}** |")

    lines.append("")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.research_scorecard",
        description="ATLAS strictly read-only unified Meta-Labeling + Exit Overlay + Monte Carlo Scorecard.",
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
    parser.add_argument("--min-train", type=int, default=20, help="Min prior trades for Meta-Labeling OOS.")
    parser.add_argument("--threshold", type=float, default=0.40, help="Meta-Labeling p_win threshold (default: 0.40).")
    parser.add_argument("--no-calibrate", action="store_true", help="Disable Platt scaling.")
    parser.add_argument("--time-stop-bars", type=int, default=12, help="Negative time-stop bar limit (default: 12).")
    parser.add_argument("--initial-capital", type=float, default=10_000.0, help="Initial capital for MC/DD.")
    parser.add_argument("--simulations", type=int, default=2_000, help="Monte Carlo paths per method (default: 2000).")
    parser.add_argument("--block-size", type=int, default=3, help="Block bootstrap block length (default: 3).")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed (default: 42).")
    parser.add_argument("--min-gate-trades", type=int, default=30, help="Min OOS trades required for full readiness gate.")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format.")
    parser.add_argument("--output", default=None, help="Optional output file (.md or .json); refuses DB suffixes.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    effective_source: TradeSource = args.source if args.source is not None else "backtest"
    exit_policy = ExitPolicySpec(
        name=f"time_stop_{args.time_stop_bars}_if_neg",
        time_stop_bars=args.time_stop_bars,
        time_stop_only_if_negative=True,
    )
    report = build_research_scorecard_from_db(
        db_path=args.db,
        timeframe=args.timeframe,
        trade_source=effective_source,
        history_files=args.history_files,
        min_train_trades=args.min_train,
        probability_threshold=args.threshold,
        calibrate_probabilities=not args.no_calibrate,
        exit_policy=exit_policy,
        initial_capital=args.initial_capital,
        n_simulations=args.simulations,
        block_size=args.block_size,
        seed=args.seed,
        min_trades_for_gate=args.min_gate_trades,
    )
    rendered = (
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json"
        else format_research_scorecard_markdown(report)
    )
    if args.output:
        out_path = Path(args.output)
        if out_path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
            raise ValueError(f"refusing to write scorecard into database path: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
