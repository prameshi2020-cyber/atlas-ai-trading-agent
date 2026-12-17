"""Standalone, strictly read-only offline Parameter Sensitivity &
Anti-Overfitting Plateau Audit module for ATLAS.

Evaluates a 2D grid of ``(meta_labeling_threshold x negative_time_stop_bars)``
over a single aligned Out-of-Sample (OOS) trade set to distinguish a
**stable profitable plateau** from an **isolated overfitted spike**.

Architecture & Safety Guarantees:
- Strictly advisory and read-only (``advisory_only: True``,
  ``execution_authority: "none"``).
- NEVER imports ``app.trading``, ``app.risk``, ``app.strategy``, or any
  network library.
- NEVER mutates databases, input files, or protected backtest/strategy code.
- Strict causality: OOS ``p_win`` scores come from causal walk-forward
  ``meta_labeling`` (Platt OOF calibrated), and exit overlays use
  conservative bar-by-bar replay from ``exit_policy_sim`` (no intra-bar
  look-ahead).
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
from app.analysis.research_scorecard import _match_oos_predictions_to_trades

__all__ = [
    "DEFAULT_THRESHOLDS",
    "DEFAULT_TIME_STOPS",
    "build_sensitivity_audit_from_candles",
    "build_sensitivity_audit_from_db",
    "diagnose_parameter_plateau",
    "format_sensitivity_audit_markdown",
    "main",
]

DEFAULT_THRESHOLDS: tuple[float, ...] = (0.30, 0.35, 0.40, 0.45)
DEFAULT_TIME_STOPS: tuple[int | None, ...] = (None, 8, 10, 12, 14, 16)


def _validate_grid(
    thresholds: Sequence[float],
    time_stops: Sequence[int | None],
) -> tuple[list[float], list[int | None]]:
    if not thresholds:
        raise ValueError("thresholds cannot be empty")
    if not time_stops:
        raise ValueError("time_stops cannot be empty")

    clean_t: list[float] = []
    for t in thresholds:
        tf = float(t)
        if not math.isfinite(tf) or not (0.0 < tf < 1.0):
            raise ValueError(f"invalid threshold (must be in (0, 1)): {t}")
        clean_t.append(tf)

    clean_ts: list[int | None] = []
    for ts in time_stops:
        if ts is None:
            clean_ts.append(None)
        else:
            ti = int(ts)
            if ti < 1:
                raise ValueError(f"invalid time_stop_bars (must be >= 1 or None): {ts}")
            clean_ts.append(ti)

    return clean_t, clean_ts


def _ts_label(ts: int | None) -> str:
    return "none" if ts is None else f"ts{ts}"


def _summarize_cell(
    *,
    threshold: float,
    time_stop_bars: int | None,
    outcomes: Sequence[Mapping[str, Any]],
    baseline_total_pnl: float,
    initial_capital: float,
) -> dict[str, Any]:
    count = len(outcomes)
    if count == 0:
        return {
            "threshold": float(threshold),
            "time_stop_bars": time_stop_bars,
            "time_stop_label": _ts_label(time_stop_bars),
            "trades": 0,
            "modified_trades": 0,
            "win_rate": None,
            "profit_factor": None,
            "total_pnl": 0.0,
            "avg_pnl": None,
            "pnl_delta_vs_baseline": float(0.0 - baseline_total_pnl),
            "max_drawdown_pct": 0.0,
            "survives_2x_fees": False,
            "positive_net_pnl": False,
        }

    pnls = [float(r["pnl"]) for r in outcomes]
    fees = [float(r.get("fee", 0.0)) for r in outcomes]
    wins = sum(1 for p in pnls if p > 0.0)
    gross_profit = float(sum(p for p in pnls if p > 0.0))
    gross_loss = float(sum(abs(p) for p in pnls if p <= 0.0))
    pf: float | None = float(gross_profit / gross_loss) if gross_loss > 1e-12 else None

    total_pnl = float(sum(pnls))
    pnl_2x_fee = float(sum(p - f for p, f in zip(pnls, fees)))
    max_dd = _compute_sequence_max_drawdown_pct(pnls, initial_capital=initial_capital)

    return {
        "threshold": float(threshold),
        "time_stop_bars": time_stop_bars,
        "time_stop_label": _ts_label(time_stop_bars),
        "trades": count,
        "modified_trades": sum(1 for r in outcomes if bool(r.get("modified"))),
        "win_rate": float(wins / count),
        "profit_factor": pf,
        "total_pnl": total_pnl,
        "avg_pnl": float(total_pnl / count),
        "pnl_delta_vs_baseline": float(total_pnl - baseline_total_pnl),
        "max_drawdown_pct": max_dd,
        "survives_2x_fees": bool(pnl_2x_fee > 0.0),
        "positive_net_pnl": bool(total_pnl > 0.0),
    }


def diagnose_parameter_plateau(
    grid: Sequence[Sequence[Mapping[str, Any]]],
    *,
    baseline_total_pnl: float,
    min_cell_trades: int = 5,
) -> dict[str, Any]:
    """Diagnose whether the top-performing parameter cell sits on a stable plateau."""
    n_rows = len(grid)
    n_cols = len(grid[0]) if n_rows > 0 else 0
    total_cells = n_rows * n_cols

    if total_cells == 0:
        return {
            "total_cells": 0,
            "active_cells": 0,
            "profitable_cells": 0,
            "profitable_cell_ratio": 0.0,
            "beats_baseline_cells": 0,
            "beats_baseline_ratio": 0.0,
            "survives_2x_fee_cells": 0,
            "best_cell": None,
            "neighbor_count": 0,
            "profitable_neighbors": 0,
            "neighbor_profitable_ratio": 0.0,
            "median_neighbor_pnl": None,
            "verdict": "NO_POSITIVE_EDGE",
        }

    flat_cells = [cell for row in grid for cell in row]
    active_cells = [c for c in flat_cells if int(c["trades"]) >= min_cell_trades]
    profitable_cells = [c for c in flat_cells if bool(c["positive_net_pnl"]) and int(c["trades"]) >= min_cell_trades]
    beats_baseline = [
        c for c in flat_cells if int(c["trades"]) >= min_cell_trades and float(c["total_pnl"]) > baseline_total_pnl
    ]
    survives_2x = [
        c for c in flat_cells if int(c["trades"]) >= min_cell_trades and bool(c["survives_2x_fees"])
    ]

    # Pick best cell among active cells (fallback to all cells if none meet min_cell_trades)
    best_r, best_c = 0, 0
    best_key = (-float("inf"), float("inf"))
    use_active_only = len(active_cells) > 0

    for r in range(n_rows):
        for c in range(n_cols):
            cell = grid[r][c]
            if use_active_only and int(cell["trades"]) < min_cell_trades:
                continue
            cand_key = (float(cell["total_pnl"]), -float(cell["max_drawdown_pct"]))
            if cand_key > best_key:
                best_key = cand_key
                best_r, best_c = r, c

    best_cell = dict(grid[best_r][best_c])
    best_pnl = float(best_cell["total_pnl"])

    # 8-connected neighborhood around (best_r, best_c)
    neighbors: list[Mapping[str, Any]] = []
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr == 0 and dc == 0:
                continue
            nr, nc = best_r + dr, best_c + dc
            if 0 <= nr < n_rows and 0 <= nc < n_cols:
                neighbors.append(grid[nr][nc])

    neighbor_count = len(neighbors)
    prof_neighbors = sum(
        1 for n in neighbors if bool(n["positive_net_pnl"]) and int(n["trades"]) >= min_cell_trades
    )
    neighbor_prof_ratio = float(prof_neighbors / neighbor_count) if neighbor_count > 0 else 0.0
    median_neighbor_pnl = (
        float(np.median([float(n["total_pnl"]) for n in neighbors]))
        if neighbors
        else None
    )

    prof_ratio = float(len(profitable_cells) / total_cells)
    beats_ratio = float(len(beats_baseline) / total_cells)

    if best_pnl <= 0.0 or int(best_cell["trades"]) < min_cell_trades:
        verdict = "NO_POSITIVE_EDGE"
    elif neighbor_prof_ratio >= 0.60 and prof_ratio >= 0.40:
        verdict = "STABLE_PLATEAU"
    elif neighbor_prof_ratio >= 0.25 or prof_ratio >= 0.20:
        verdict = "NARROW_RIDGE"
    else:
        verdict = "ISOLATED_SPIKE_OVERFIT_RISK"

    return {
        "total_cells": total_cells,
        "active_cells": len(active_cells),
        "min_cell_trades": int(min_cell_trades),
        "profitable_cells": len(profitable_cells),
        "profitable_cell_ratio": prof_ratio,
        "beats_baseline_cells": len(beats_baseline),
        "beats_baseline_ratio": beats_ratio,
        "survives_2x_fee_cells": len(survives_2x),
        "best_cell": best_cell,
        "neighbor_count": neighbor_count,
        "profitable_neighbors": prof_neighbors,
        "neighbor_profitable_ratio": neighbor_prof_ratio,
        "median_neighbor_pnl": median_neighbor_pnl,
        "verdict": verdict,
    }


def _assemble_sensitivity_report(
    *,
    meta_report: Mapping[str, Any],
    candles_by_symbol: Mapping[str, pd.DataFrame],
    candidate_trades: Sequence[Mapping[str, Any]],
    thresholds: Sequence[float],
    time_stops: Sequence[int | None],
    initial_capital: float,
    exit_slippage_pct: float,
    min_cell_trades: int,
    regime_config: RegimeConfig | None,
) -> dict[str, Any]:
    clean_t, clean_ts = _validate_grid(thresholds, time_stops)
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

    pwin_queues: dict[tuple[str, str, str], deque[float]] = {}
    for pred, _ in matched_pairs:
        dt = _parse_timestamp(pred.get("entry_time"))
        if dt is None:
            continue
        key = (
            str(pred.get("symbol") or "").strip().upper(),
            str(pred.get("side") or "").strip().upper(),
            dt.isoformat(),
        )
        pwin_queues.setdefault(key, deque()).append(float(pred["p_win"]))

    p_wins: list[float] = []
    for ctx in contexts:
        key = (ctx["symbol"], ctx["side"], ctx["entry_time"])
        q = pwin_queues.get(key)
        p_wins.append(q.popleft() if q else 0.0)

    # Replay each time_stop policy ONCE across all aligned OOS contexts
    replayed_by_ts: dict[int | None, list[dict[str, Any]]] = {}
    for ts in clean_ts:
        policy = (
            ExitPolicySpec(name="baseline")
            if ts is None
            else ExitPolicySpec(
                name=f"time_stop_{ts}_if_neg",
                time_stop_bars=ts,
                time_stop_only_if_negative=True,
            )
        )
        replayed_by_ts[ts] = [
            _replay_single_trade(ctx, policy, exit_slippage_pct=exit_slippage_pct)
            for ctx in contexts
        ]

    # Compute unmodified all-OOS baseline reference
    baseline_outcomes = (
        replayed_by_ts[None]
        if None in replayed_by_ts
        else [
            _replay_single_trade(ctx, ExitPolicySpec(name="baseline"), exit_slippage_pct=exit_slippage_pct)
            for ctx in contexts
        ]
    )
    baseline_pnls = [float(r["pnl"]) for r in baseline_outcomes]
    baseline_total_pnl = float(sum(baseline_pnls))
    baseline_max_dd = _compute_sequence_max_drawdown_pct(
        baseline_pnls, initial_capital=initial_capital
    )

    grid: list[list[dict[str, Any]]] = []
    for thr in clean_t:
        row_cells: list[dict[str, Any]] = []
        for ts in clean_ts:
            filtered_outcomes = [
                out for p_win, out in zip(p_wins, replayed_by_ts[ts]) if p_win >= thr
            ]
            row_cells.append(
                _summarize_cell(
                    threshold=thr,
                    time_stop_bars=ts,
                    outcomes=filtered_outcomes,
                    baseline_total_pnl=baseline_total_pnl,
                    initial_capital=initial_capital,
                )
            )
        grid.append(row_cells)

    diagnosis = diagnose_parameter_plateau(
        grid,
        baseline_total_pnl=baseline_total_pnl,
        min_cell_trades=min_cell_trades,
    )

    return {
        "advisory_only": True,
        "execution_authority": "none",
        "timeframe": str(meta_report.get("timeframe") or "unknown"),
        "trade_source": str(meta_report.get("trade_source") or "backtest"),
        "candle_counts": dict(meta_report.get("candle_counts") or {}),
        "aligned_oos_trades": len(contexts),
        "baseline_oos": {
            "trades": len(baseline_outcomes),
            "total_pnl": baseline_total_pnl,
            "max_drawdown_pct": baseline_max_dd,
        },
        "thresholds": clean_t,
        "time_stops": clean_ts,
        "grid": grid,
        "plateau_diagnosis": diagnosis,
    }


def build_sensitivity_audit_from_candles(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    timeframe: str = "1h",
    min_train_trades: int = 20,
    thresholds: Sequence[float] = DEFAULT_THRESHOLDS,
    time_stops: Sequence[int | None] = DEFAULT_TIME_STOPS,
    calibrate_probabilities: bool = True,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    min_cell_trades: int = 5,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Pure in-memory, DB-free 2D parameter sensitivity & plateau audit."""
    clean_t, clean_ts = _validate_grid(thresholds, time_stops)
    normalized = _normalize_in_memory_candles(candles_by_symbol)
    meta_report = build_meta_labeling_report_from_candles(
        normalized,
        timeframe=timeframe,
        min_train_trades=min_train_trades,
        probability_threshold=clean_t[0],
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
    return _assemble_sensitivity_report(
        meta_report=meta_report,
        candles_by_symbol=normalized,
        candidate_trades=candidate_trades,
        thresholds=clean_t,
        time_stops=clean_ts,
        initial_capital=initial_capital,
        exit_slippage_pct=slippage_pct,
        min_cell_trades=min_cell_trades,
        regime_config=regime_config,
    )


def build_sensitivity_audit_from_db(
    db_path: str | Path | None = "data/atlas.db",
    *,
    timeframe: str = "5m",
    trade_source: TradeSource = "backtest",
    history_files: Sequence[str | Path] | None = None,
    min_train_trades: int = 20,
    thresholds: Sequence[float] = DEFAULT_THRESHOLDS,
    time_stops: Sequence[int | None] = DEFAULT_TIME_STOPS,
    calibrate_probabilities: bool = True,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    min_cell_trades: int = 5,
    regime_config: RegimeConfig | None = None,
) -> dict[str, Any]:
    """Strictly read-only offline 2D sensitivity audit from files or SQLite."""
    clean_t, clean_ts = _validate_grid(thresholds, time_stops)
    meta_report = build_meta_labeling_report_from_db(
        db_path=db_path,
        timeframe=timeframe,
        trade_source=trade_source,
        history_files=history_files,
        min_train_trades=min_train_trades,
        probability_threshold=clean_t[0],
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

    return _assemble_sensitivity_report(
        meta_report=meta_report,
        candles_by_symbol=candles,
        candidate_trades=candidate_trades,
        thresholds=clean_t,
        time_stops=clean_ts,
        initial_capital=initial_capital,
        exit_slippage_pct=slippage_pct,
        min_cell_trades=min_cell_trades,
        regime_config=regime_config,
    )


def format_sensitivity_audit_markdown(report: Mapping[str, Any]) -> str:
    candles = report.get("candle_counts") or {}
    candle_str = ", ".join(f"{k}={v}" for k, v in sorted(candles.items())) or "none"
    base = report["baseline_oos"]
    diag = report["plateau_diagnosis"]
    time_stops = report["time_stops"]
    grid = report["grid"]

    ts_headers = [f"`{_ts_label(ts)}`" for ts in time_stops]
    lines = [
        "# ATLAS Offline Parameter Sensitivity & Anti-Overfitting Plateau Audit",
        "",
        f"Timeframe: `{report['timeframe']}` | Source: `{report['trade_source']}` | "
        f"Aligned OOS Trades: **{report['aligned_oos_trades']}** | "
        f"Baseline OOS PnL: **`{base['total_pnl']:+.2f}`** (DD `{base['max_drawdown_pct']:.1f}%`)",
        f"Candles: `{candle_str}`",
        "",
        "> Strictly read-only offline anti-overfitting audit (`execution_authority: none`). "
        "No orders are issued and no risk, broker, backtest, or strategy files are modified.",
        "",
        "## 1. 2D Net PnL Grid (`Threshold \\ Negative Time-Stop`)",
        "",
        "| Threshold | Trades | " + " | ".join(ts_headers) + " |",
        "| ---: | ---: | " + " | ".join("---:" for _ in ts_headers) + " |",
    ]

    for row in grid:
        thr = row[0]["threshold"]
        trades = row[0]["trades"]
        vals = []
        for cell in row:
            pnl_s = f"{cell['total_pnl']:+.1f}"
            if cell["survives_2x_fees"]:
                pnl_s = f"**{pnl_s}**"
            vals.append(pnl_s)
        lines.append(f"| `{thr:.2f}` | {trades} | " + " | ".join(vals) + " |")

    lines.extend(
        [
            "",
            "> Bold cells survive **2.0x** round-trip fee stress with positive net PnL.",
            "",
            "## 2. 2D Max Drawdown % Grid",
            "",
            "| Threshold | " + " | ".join(ts_headers) + " |",
            "| ---: | " + " | ".join("---:" for _ in ts_headers) + " |",
        ]
    )
    for row in grid:
        thr = row[0]["threshold"]
        dds = [f"{cell['max_drawdown_pct']:.1f}%" for cell in row]
        lines.append(f"| `{thr:.2f}` | " + " | ".join(dds) + " |")

    best = diag.get("best_cell")
    best_str = (
        f"threshold=`{best['threshold']:.2f}`, time_stop=`{best['time_stop_label']}` "
        f"(PnL `{best['total_pnl']:+.2f}`, DD `{best['max_drawdown_pct']:.1f}%`, "
        f"trades={best['trades']}, PF={best['profit_factor']:.2f})"
        if best is not None and best.get("profit_factor") is not None
        else (
            f"threshold=`{best['threshold']:.2f}`, time_stop=`{best['time_stop_label']}` "
            f"(PnL `{best['total_pnl']:+.2f}`, DD `{best['max_drawdown_pct']:.1f}%`, trades={best['trades']})"
            if best is not None
            else "none"
        )
    )
    med_nb = (
        f"{diag['median_neighbor_pnl']:+.2f}"
        if isinstance(diag.get("median_neighbor_pnl"), (int, float))
        else "n/a"
    )

    lines.extend(
        [
            "",
            "## 3. Anti-Overfitting Plateau Diagnosis",
            "",
            f"- Plateau Verdict: **`{diag['verdict']}`**",
            f"- Top Cell: {best_str}",
            f"- Profitable Grid Cells (trades >= {diag.get('min_cell_trades', 5)}): "
            f"**{diag['profitable_cells']} / {diag['total_cells']}** ({diag['profitable_cell_ratio'] * 100.0:.1f}%)",
            f"- Cells Beating Baseline OOS: "
            f"**{diag['beats_baseline_cells']} / {diag['total_cells']}** ({diag['beats_baseline_ratio'] * 100.0:.1f}%)",
            f"- Cells Surviving 2.0x Fees: **{diag['survives_2x_fee_cells']} / {diag['total_cells']}**",
            f"- 8-Neighbor Stability Around Top Cell: "
            f"**{diag['profitable_neighbors']} / {diag['neighbor_count']}** profitable "
            f"({diag['neighbor_profitable_ratio'] * 100.0:.1f}%), Median Neighbor PnL: **`{med_nb}`**",
            "",
        ]
    )
    return "\n".join(lines)


def _parse_thresholds_arg(raw: str) -> list[float]:
    return [float(part.strip()) for part in raw.split(",") if part.strip()]


def _parse_time_stops_arg(raw: str) -> list[int | None]:
    out: list[int | None] = []
    for part in raw.split(","):
        token = part.strip().lower()
        if not token:
            continue
        out.append(None if token in ("none", "off", "0") else int(token))
    return out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.sensitivity_audit",
        description="ATLAS strictly read-only offline 2D Parameter Sensitivity & Anti-Overfitting Audit.",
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
    parser.add_argument("--thresholds", default="0.30,0.35,0.40,0.45", help="Comma-separated p_win thresholds.")
    parser.add_argument("--time-stops", default="none,8,10,12,14,16", help="Comma-separated negative time-stop bars (use 'none' for off).")
    parser.add_argument("--min-cell-trades", type=int, default=5, help="Min trades for a cell to count as active (default: 5).")
    parser.add_argument("--no-calibrate", action="store_true", help="Disable Platt scaling.")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format.")
    parser.add_argument("--output", default=None, help="Optional output file (.md or .json); refuses DB suffixes.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    effective_source: TradeSource = args.source if args.source is not None else "backtest"
    report = build_sensitivity_audit_from_db(
        db_path=args.db,
        timeframe=args.timeframe,
        trade_source=effective_source,
        history_files=args.history_files,
        min_train_trades=args.min_train,
        thresholds=_parse_thresholds_arg(args.thresholds),
        time_stops=_parse_time_stops_arg(args.time_stops),
        calibrate_probabilities=not args.no_calibrate,
        min_cell_trades=args.min_cell_trades,
    )
    rendered = (
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json"
        else format_sensitivity_audit_markdown(report)
    )
    if args.output:
        out_path = Path(args.output)
        if out_path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
            raise ValueError(f"refusing to write sensitivity audit into database path: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
