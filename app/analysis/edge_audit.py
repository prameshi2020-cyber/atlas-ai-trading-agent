"""Standalone, strictly read-only offline Regime x Side Expectancy,
Causal Dynamic EV-Threshold, and Regime-Transition Audit module for ATLAS.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``,
  ``app.risk``, or ``app.strategy``, NEVER mutates databases or input
  files, and NEVER executes orders or alters risk/strategy parameters.
- Strict causality:
  * Delegates trade scoring to ``meta_labeling`` (causal indicator
    prefixes + walk-forward L2 logistic regression + causal OOF Platt
    scaling).
  * Dynamic EV threshold for trade ``i`` estimates empirical payoff
    ratio ``b_i = AvgWin(<i) / AvgLoss(<i)`` and break-even probability
    ``p_BE_i = 1 / (1 + b_i)`` strictly from prior OOS trades ``0 .. i-1``.
- Strict JSON serialization (``allow_nan=False`` compatible).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.indicators import calculate_indicators
from app.analysis.meta_labeling import (
    FORBIDDEN_DB_SUFFIXES,
    TradeSource,
    _load_candles_from_history_files,
    _normalize_in_memory_candles,
    _read_candles_by_symbol,
    build_meta_labeling_report_from_candles,
    build_meta_labeling_report_from_db,
)
from app.analysis.regime import RegimeConfig, classify_regime

__all__ = [
    "build_edge_audit_report_from_candles",
    "build_edge_audit_report_from_db",
    "compute_causal_ev_comparison",
    "compute_regime_side_matrix",
    "compute_regime_transitions",
    "format_edge_audit_markdown",
    "main",
]


def _summarize_cohort(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    count = len(rows)
    if count == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": None,
            "total_pnl": 0.0,
            "total_fee": 0.0,
            "gross_pnl": 0.0,
            "avg_pnl": None,
            "avg_win": None,
            "avg_loss_abs": None,
            "payoff_ratio": None,
            "break_even_win_rate": None,
            "profit_factor": None,
            "advisory_quarter_kelly": 0.0,
            "verdict": "INSUFFICIENT_DATA",
        }

    pnls = [float(r["pnl"]) for r in rows]
    fees = [float(r.get("fee", 0.0)) for r in rows]
    win_pnls = [p for p in pnls if p > 0.0]
    loss_pnls = [abs(p) for p in pnls if p <= 0.0]

    wins = len(win_pnls)
    losses = len(loss_pnls)
    win_rate = wins / count
    total_pnl = float(sum(pnls))
    total_fee = float(sum(fees))
    gross_pnl = float(total_pnl + total_fee)
    avg_pnl = float(total_pnl / count)

    avg_win = float(sum(win_pnls) / wins) if wins > 0 else None
    avg_loss_abs = float(sum(loss_pnls) / losses) if losses > 0 else None

    if avg_win is not None and avg_loss_abs is not None and avg_loss_abs > 1e-12:
        payoff_ratio: float | None = float(avg_win / avg_loss_abs)
        break_even_win_rate: float | None = float(1.0 / (1.0 + payoff_ratio))
    else:
        payoff_ratio = None
        break_even_win_rate = None

    gross_profit = float(sum(win_pnls))
    gross_loss = float(sum(loss_pnls))
    profit_factor: float | None = (
        float(gross_profit / gross_loss) if gross_loss > 1e-12 else None
    )

    if payoff_ratio is not None and payoff_ratio > 1e-12:
        full_kelly = win_rate - ((1.0 - win_rate) / payoff_ratio)
        q_kelly = float(min(0.25, max(0.0, 0.25 * full_kelly)))
    else:
        q_kelly = 0.0

    if avg_pnl > 1e-9:
        verdict = "POSITIVE_EDGE"
    elif avg_pnl < -1e-9:
        verdict = "NEGATIVE_EDGE"
    else:
        verdict = "FLAT"

    return {
        "trades": count,
        "wins": wins,
        "losses": losses,
        "win_rate": float(win_rate),
        "total_pnl": total_pnl,
        "total_fee": total_fee,
        "gross_pnl": gross_pnl,
        "avg_pnl": avg_pnl,
        "avg_win": avg_win,
        "avg_loss_abs": avg_loss_abs,
        "payoff_ratio": payoff_ratio,
        "break_even_win_rate": break_even_win_rate,
        "profit_factor": profit_factor,
        "advisory_quarter_kelly": q_kelly,
        "verdict": verdict,
    }


def compute_regime_side_matrix(
    predictions: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Group OOS predictions by (regime, side) and compute payoff/expectancy stats."""
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in predictions:
        regime = str(row.get("regime") or "UNKNOWN").strip().upper()
        side = str(row.get("side") or "UNKNOWN").strip().upper()
        grouped.setdefault((regime, side), []).append(row)

    matrix: list[dict[str, Any]] = []
    for (regime, side) in sorted(grouped):
        stats = _summarize_cohort(grouped[(regime, side)])
        matrix.append(
            {
                "regime": regime,
                "side": side,
                **stats,
            }
        )
    matrix.sort(key=lambda item: (-float(item["total_pnl"]), item["regime"], item["side"]))
    return matrix


def compute_causal_ev_comparison(
    predictions: Sequence[Mapping[str, Any]],
    *,
    fixed_threshold: float = 0.40,
    ev_margin: float = 0.03,
    ev_min_history: int = 10,
    min_threshold: float = 0.20,
    max_threshold: float = 0.85,
) -> dict[str, Any]:
    """Compare Baseline, Fixed Threshold, and Causal Dynamic EV Threshold on OOS trades.

    For trade ``i >= ev_min_history``, estimates empirical payoff ratio
    ``b_i = AvgWin(0..i-1) / AvgLoss(0..i-1)`` strictly from prior OOS trades
    and accepts trade ``i`` iff ``p_win >= clamp(1/(1+b_i) + ev_margin)``.
    """
    if not (0.0 < fixed_threshold < 1.0):
        raise ValueError("fixed_threshold must be in (0, 1)")
    if not math.isfinite(ev_margin) or ev_margin < -0.25 or ev_margin > 0.50:
        raise ValueError("ev_margin must be finite and within [-0.25, 0.50]")
    if ev_min_history < 2:
        raise ValueError("ev_min_history must be at least 2")

    n = len(predictions)
    if n <= ev_min_history:
        empty = _summarize_cohort([])
        return {
            "status": "insufficient_oos_for_ev_audit",
            "ev_min_history": ev_min_history,
            "ev_margin": float(ev_margin),
            "fixed_threshold": float(fixed_threshold),
            "evaluated_trades": 0,
            "mean_causal_break_even_p": None,
            "mean_causal_ev_threshold": None,
            "baseline_all": empty,
            "fixed_threshold_cohort": empty,
            "causal_ev_cohort": empty,
            "ev_vs_baseline_pnl_delta": 0.0,
            "ev_vs_fixed_pnl_delta": 0.0,
            "decisions": [],
        }

    eval_rows: list[Mapping[str, Any]] = []
    fixed_rows: list[Mapping[str, Any]] = []
    ev_rows: list[Mapping[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    be_list: list[float] = []
    thr_list: list[float] = []

    for i in range(ev_min_history, n):
        history = predictions[:i]
        prior_wins = [float(r["pnl"]) for r in history if float(r["pnl"]) > 0.0]
        prior_losses = [abs(float(r["pnl"])) for r in history if float(r["pnl"]) <= 0.0]

        if prior_wins and prior_losses:
            avg_w = sum(prior_wins) / len(prior_wins)
            avg_l = sum(prior_losses) / len(prior_losses)
            if avg_l > 1e-12:
                b_i = avg_w / avg_l
                p_be_i = 1.0 / (1.0 + b_i)
            else:
                b_i = 1.0
                p_be_i = 0.50
        else:
            b_i = 1.0
            p_be_i = 0.50

        thr_i = float(min(max_threshold, max(min_threshold, p_be_i + ev_margin)))
        row = predictions[i]
        p_win = float(row["p_win"])
        fixed_acc = p_win >= fixed_threshold
        ev_acc = p_win >= thr_i
        est_ev_r = float(p_win * b_i - (1.0 - p_win))

        be_list.append(float(p_be_i))
        thr_list.append(thr_i)
        eval_rows.append(row)
        if fixed_acc:
            fixed_rows.append(row)
        if ev_acc:
            ev_rows.append(row)

        decisions.append(
            {
                "symbol": str(row.get("symbol") or ""),
                "side": str(row.get("side") or ""),
                "entry_time": str(row.get("entry_time") or ""),
                "regime": str(row.get("regime") or ""),
                "p_win": p_win,
                "causal_payoff_ratio": float(b_i),
                "causal_break_even_p": float(p_be_i),
                "causal_ev_threshold": thr_i,
                "estimated_ev_r": est_ev_r,
                "fixed_accepted": fixed_acc,
                "ev_accepted": ev_acc,
                "pnl": float(row["pnl"]),
                "fee": float(row.get("fee", 0.0)),
            }
        )

    base_stats = _summarize_cohort(eval_rows)
    fixed_stats = _summarize_cohort(fixed_rows)
    ev_stats = _summarize_cohort(ev_rows)

    return {
        "status": "ok",
        "ev_min_history": ev_min_history,
        "ev_margin": float(ev_margin),
        "fixed_threshold": float(fixed_threshold),
        "evaluated_trades": len(eval_rows),
        "mean_causal_break_even_p": float(np.mean(be_list)),
        "mean_causal_ev_threshold": float(np.mean(thr_list)),
        "baseline_all": base_stats,
        "fixed_threshold_cohort": fixed_stats,
        "causal_ev_cohort": ev_stats,
        "ev_vs_baseline_pnl_delta": float(ev_stats["total_pnl"] - base_stats["total_pnl"]),
        "ev_vs_fixed_pnl_delta": float(ev_stats["total_pnl"] - fixed_stats["total_pnl"]),
        "decisions": decisions,
    }


def compute_regime_transitions(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    warmup_bars: int = 55,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Compute causal Markov regime transition probabilities and persistence stats."""
    transition_counts: dict[str, dict[str, int]] = {}
    run_lengths: dict[str, list[int]] = {}
    total_observations = 0
    total_transitions = 0

    for symbol in sorted(candles_by_symbol):
        df = candles_by_symbol[symbol]
        if df.empty or len(df) <= warmup_bars:
            continue
        try:
            ind_df = calculate_indicators(df.copy())
        except (ValueError, TypeError, KeyError):
            continue

        seq: list[str] = []
        for idx in range(warmup_bars, len(ind_df)):
            try:
                snap = classify_regime(ind_df.iloc[: idx + 1], config=regime_config)
            except (ValueError, TypeError, KeyError):
                continue
            seq.append(str(snap.regime))

        if not seq:
            continue

        total_observations += len(seq)
        # Track contiguous run lengths per regime
        cur_regime = seq[0]
        cur_len = 1
        for nxt in seq[1:]:
            transition_counts.setdefault(cur_regime, {})
            transition_counts[cur_regime][nxt] = (
                transition_counts[cur_regime].get(nxt, 0) + 1
            )
            total_transitions += 1
            if nxt == cur_regime:
                cur_len += 1
            else:
                run_lengths.setdefault(cur_regime, []).append(cur_len)
                cur_regime = nxt
                cur_len = 1
        run_lengths.setdefault(cur_regime, []).append(cur_len)

    all_regimes = sorted(set(run_lengths.keys()) | set(transition_counts.keys()))
    persistence: dict[str, dict[str, Any]] = {}
    probabilities: dict[str, dict[str, float]] = {}

    for reg in all_regimes:
        runs = run_lengths.get(reg, [])
        obs_count = int(sum(runs))
        row_counts = transition_counts.get(reg, {})
        row_total = int(sum(row_counts.values()))
        if row_total > 0:
            probabilities[reg] = {
                dst: float(row_counts.get(dst, 0) / row_total)
                for dst in all_regimes
            }
            stay_prob: float | None = float(row_counts.get(reg, 0) / row_total)
        else:
            probabilities[reg] = {dst: 0.0 for dst in all_regimes}
            stay_prob = None

        persistence[reg] = {
            "bars": obs_count,
            "share_pct": float(obs_count / total_observations) if total_observations > 0 else 0.0,
            "episodes": len(runs),
            "avg_duration_bars": float(sum(runs) / len(runs)) if runs else None,
            "max_duration_bars": int(max(runs)) if runs else 0,
            "stay_probability": stay_prob,
        }

    return {
        "total_classified_bars": total_observations,
        "total_transitions": total_transitions,
        "regimes": all_regimes,
        "persistence": persistence,
        "transition_probabilities": probabilities,
    }


def _assemble_edge_audit_report(
    *,
    meta_report: Mapping[str, Any],
    candles_by_symbol: Mapping[str, pd.DataFrame],
    fixed_threshold: float,
    ev_margin: float,
    ev_min_history: int,
    regime_config: RegimeConfig | None,
) -> dict[str, Any]:
    wf = meta_report.get("walk_forward") or {}
    predictions = list(wf.get("predictions") or [])

    overall_oos = _summarize_cohort(predictions)
    regime_side_matrix = compute_regime_side_matrix(predictions)
    causal_ev = compute_causal_ev_comparison(
        predictions,
        fixed_threshold=fixed_threshold,
        ev_margin=ev_margin,
        ev_min_history=ev_min_history,
    )
    transitions = compute_regime_transitions(
        candles_by_symbol,
        regime_config=regime_config,
    )

    best_cell = regime_side_matrix[0] if regime_side_matrix else None
    worst_cell = regime_side_matrix[-1] if regime_side_matrix else None

    return {
        "advisory_only": True,
        "execution_authority": "none",
        "timeframe": str(meta_report.get("timeframe") or "unknown"),
        "trade_source": str(meta_report.get("trade_source") or "backtest"),
        "candle_counts": dict(meta_report.get("candle_counts") or {}),
        "calibration": dict(wf.get("calibration") or {}),
        "overall_oos": overall_oos,
        "regime_side_matrix": regime_side_matrix,
        "best_regime_side": (
            {"regime": best_cell["regime"], "side": best_cell["side"], "total_pnl": best_cell["total_pnl"]}
            if best_cell is not None
            else None
        ),
        "worst_regime_side": (
            {"regime": worst_cell["regime"], "side": worst_cell["side"], "total_pnl": worst_cell["total_pnl"]}
            if worst_cell is not None
            else None
        ),
        "causal_ev_comparison": causal_ev,
        "regime_transitions": transitions,
    }


def build_edge_audit_report_from_candles(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    timeframe: str = "1h",
    round_trip_cost_pct: float = 0.30,
    min_train_trades: int = 20,
    fixed_threshold: float = 0.40,
    ev_margin: float = 0.03,
    ev_min_history: int = 10,
    calibrate_probabilities: bool = True,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Pure in-memory, DB-free Regime x Side & Causal EV Edge Audit."""
    normalized = _normalize_in_memory_candles(candles_by_symbol)
    meta_report = build_meta_labeling_report_from_candles(
        normalized,
        timeframe=timeframe,
        round_trip_cost_pct=round_trip_cost_pct,
        min_train_trades=min_train_trades,
        probability_threshold=fixed_threshold,
        calibrate_probabilities=calibrate_probabilities,
        regime_config=regime_config,
    )
    return _assemble_edge_audit_report(
        meta_report=meta_report,
        candles_by_symbol=normalized,
        fixed_threshold=fixed_threshold,
        ev_margin=ev_margin,
        ev_min_history=ev_min_history,
        regime_config=regime_config,
    )


def build_edge_audit_report_from_db(
    db_path: str | Path | None = "data/atlas.db",
    *,
    timeframe: str = "5m",
    trade_source: TradeSource = "backtest",
    history_files: Sequence[str | Path] | None = None,
    round_trip_cost_pct: float = 0.30,
    min_train_trades: int = 20,
    fixed_threshold: float = 0.40,
    ev_margin: float = 0.03,
    ev_min_history: int = 10,
    calibrate_probabilities: bool = True,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Strictly read-only offline Edge Audit from history files or read-only SQLite."""
    meta_report = build_meta_labeling_report_from_db(
        db_path=db_path,
        timeframe=timeframe,
        trade_source=trade_source,
        history_files=history_files,
        round_trip_cost_pct=round_trip_cost_pct,
        min_train_trades=min_train_trades,
        probability_threshold=fixed_threshold,
        calibrate_probabilities=calibrate_probabilities,
        regime_config=regime_config,
    )
    if history_files:
        candles = _load_candles_from_history_files(history_files)
    else:
        assert db_path is not None
        candles = _read_candles_by_symbol(Path(db_path), timeframe=timeframe)

    return _assemble_edge_audit_report(
        meta_report=meta_report,
        candles_by_symbol=candles,
        fixed_threshold=fixed_threshold,
        ev_margin=ev_margin,
        ev_min_history=ev_min_history,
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


def format_edge_audit_markdown(report: Mapping[str, Any]) -> str:
    candles = report.get("candle_counts") or {}
    candle_str = ", ".join(f"{k}={v}" for k, v in sorted(candles.items())) or "none"
    overall = report["overall_oos"]
    ev = report["causal_ev_comparison"]
    trans = report["regime_transitions"]

    lines = [
        "# ATLAS Offline Regime x Side Expectancy & Causal EV Audit",
        "",
        f"Timeframe: `{report['timeframe']}` | Source: `{report['trade_source']}` | Candles: `{candle_str}`",
        "",
        "> Strictly read-only offline research report (`execution_authority: none`). "
        "No orders are issued and no risk, broker, or strategy parameters are modified.",
        "",
        "## 1. Overall OOS Payoff Asymmetry & Break-Even Profile",
        "",
        "| OOS Trades | Win Rate | Avg Win | Avg Loss | Payoff Ratio (b) | Break-Even WR | Expectancy / Trade | Total PnL | Total Fee | Advisory Q-Kelly |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| {overall['trades']} | {_fmt_pct(overall['win_rate'])} | {_fmt_num(overall['avg_win'])} | "
        f"{_fmt_num(overall['avg_loss_abs'])} | {_fmt_num(overall['payoff_ratio'])} | "
        f"{_fmt_pct(overall['break_even_win_rate'])} | {_fmt_num(overall['avg_pnl'])} | "
        f"{_fmt_num(overall['total_pnl'])} | {_fmt_num(overall['total_fee'])} | "
        f"{_fmt_pct(overall['advisory_quarter_kelly'])} |",
        "",
        "## 2. Regime x Side Edge Matrix (Sorted by Total PnL)",
        "",
        "| Regime | Side | Trades | Win Rate | Payoff (b) | Break-Even WR | Avg PnL | Total PnL | Total Fee | Q-Kelly | Verdict |",
        "| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]

    matrix = report.get("regime_side_matrix") or []
    if matrix:
        for row in matrix:
            lines.append(
                f"| {row['regime']} | {row['side']} | {row['trades']} | {_fmt_pct(row['win_rate'])} | "
                f"{_fmt_num(row['payoff_ratio'])} | {_fmt_pct(row['break_even_win_rate'])} | "
                f"{_fmt_num(row['avg_pnl'])} | {_fmt_num(row['total_pnl'])} | "
                f"{_fmt_num(row['total_fee'])} | {_fmt_pct(row['advisory_quarter_kelly'])} | "
                f"**{row['verdict']}** |"
            )
    else:
        lines.append("| (none) | - | 0 | n/a | n/a | n/a | n/a | 0.00 | 0.00 | 0.0% | INSUFFICIENT_DATA |")

    lines.extend(
        [
            "",
            "## 3. Causal Dynamic EV Threshold vs. Fixed Threshold (Post-Warmup OOS)",
            "",
            f"- Status: `{ev['status']}` | Evaluated OOS Trades: **{ev['evaluated_trades']}** | "
            f"Mean Causal Break-Even WR: **{_fmt_pct(ev['mean_causal_break_even_p'])}** | "
            f"Mean Causal EV Threshold (margin `{ev['ev_margin']:+.2f}`): **{_fmt_pct(ev['mean_causal_ev_threshold'])}**",
            "",
            "| Cohort | Trades | Win Rate | Payoff (b) | Avg PnL | Total PnL | Total Fee | Verdict |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for label, key in (
        ("Baseline (all evaluated OOS)", "baseline_all"),
        (f"Fixed Threshold (p_win >= {ev['fixed_threshold']:.2f})", "fixed_threshold_cohort"),
        (f"Causal Dynamic EV (p_win >= p_BE + {ev['ev_margin']:.2f})", "causal_ev_cohort"),
    ):
        c = ev[key]
        lines.append(
            f"| {label} | {c['trades']} | {_fmt_pct(c['win_rate'])} | "
            f"{_fmt_num(c['payoff_ratio'])} | {_fmt_num(c['avg_pnl'])} | "
            f"{_fmt_num(c['total_pnl'])} | {_fmt_num(c['total_fee'])} | **{c['verdict']}** |"
        )

    lines.extend(
        [
            "",
            "## 4. Causal Regime Persistence & Markov Transitions",
            "",
            f"- Classified Bars: **{trans['total_classified_bars']}** | Observed Transitions: **{trans['total_transitions']}**",
            "",
            "| Regime | Bars | Share % | Episodes | Avg Duration (Bars) | Max Duration | Stay Prob |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    regimes = trans.get("regimes") or []
    persistence = trans.get("persistence") or {}
    if regimes:
        for reg in regimes:
            p = persistence[reg]
            lines.append(
                f"| {reg} | {p['bars']} | {_fmt_pct(p['share_pct'])} | {p['episodes']} | "
                f"{_fmt_num(p['avg_duration_bars'], 1)} | {p['max_duration_bars']} | "
                f"{_fmt_pct(p['stay_probability'])} |"
            )
    else:
        lines.append("| (none) | 0 | 0.0% | 0 | n/a | 0 | n/a |")

    lines.append("")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.edge_audit",
        description="ATLAS strictly read-only offline Regime x Side & Causal EV Edge Audit.",
    )
    parser.add_argument("--db", default="data/atlas.db", help="Path to SQLite DB (read-only).")
    parser.add_argument(
        "--history-files",
        nargs="+",
        default=None,
        help="Optional CSV/JSON OHLCV history files.",
    )
    parser.add_argument("--timeframe", default="5m", help="Timeframe label (default: 5m).")
    parser.add_argument(
        "--source",
        choices=("journal", "backtest", "combined"),
        default=None,
        help="Trade source (defaults to backtest when --history-files is given, else backtest).",
    )
    parser.add_argument("--cost-pct", type=float, default=0.30, help="Round-trip cost pct (default: 0.30).")
    parser.add_argument("--min-train", type=int, default=20, help="Min prior trades for Meta-Labeling OOS.")
    parser.add_argument("--fixed-threshold", type=float, default=0.40, help="Fixed p_win threshold for comparison.")
    parser.add_argument("--ev-margin", type=float, default=0.03, help="Safety margin above causal break-even WR (default: 0.03).")
    parser.add_argument("--ev-min-history", type=int, default=10, help="Min prior OOS trades before dynamic EV scoring (default: 10).")
    parser.add_argument("--no-calibrate", action="store_true", help="Disable Platt scaling.")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format.")
    parser.add_argument("--output", default=None, help="Optional output file path (.md or .json); refuses DB suffixes.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    effective_source: TradeSource = args.source if args.source is not None else "backtest"
    report = build_edge_audit_report_from_db(
        db_path=args.db,
        timeframe=args.timeframe,
        trade_source=effective_source,
        history_files=args.history_files,
        round_trip_cost_pct=args.cost_pct,
        min_train_trades=args.min_train,
        fixed_threshold=args.fixed_threshold,
        ev_margin=args.ev_margin,
        ev_min_history=args.ev_min_history,
        calibrate_probabilities=not args.no_calibrate,
    )
    rendered = (
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json"
        else format_edge_audit_markdown(report)
    )
    if args.output:
        out_path = Path(args.output)
        if out_path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
            raise ValueError(f"refusing to write edge audit into database path: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
