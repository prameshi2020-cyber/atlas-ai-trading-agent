"""Standalone, strictly read-only offline MAE/MFE & Trade Excursion Audit
module for ATLAS.

Measures intra-trade price excursion (Maximum Favorable Excursion and
Maximum Adverse Excursion) normalized by causal entry ATR, computes
Edge Ratio (E-Ratio = Mean MFE_ATR / Mean MAE_ATR), diagnoses whether
losing trades stem from late/adverse entries vs. profit giveback, and
breaks down excursion profiles by (Regime x Side) and Exit Reason.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``,
  ``app.risk``, or ``app.strategy``, NEVER mutates databases or input
  files, and NEVER issues orders or alters risk/strategy parameters.
- Strict causality for entry context: indicators, ``entry_atr_pct``, and
  ``classify_regime`` are computed strictly on candles prior to
  ``entry_time`` (``timestamp < entry_time``).
- Strict JSON serialization (``allow_nan=False`` compatible).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from app.analysis.backtest import BacktestEngine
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
from app.analysis.strategy import StrategyEngine

__all__ = [
    "build_excursion_audit_from_candles",
    "build_excursion_audit_from_db",
    "compute_trade_excursions",
    "format_excursion_audit_markdown",
    "main",
]


def _simulate_backtest_trades_with_prices(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    initial_capital: float = 10_000.0,
    fee_pct: float = 0.10,
    slippage_pct: float = 0.05,
    stop_loss_atr: float | None = 1.5,
    take_profit_atr: float | None = 3.0,
    buy_threshold: float = 0.60,
    sell_threshold: float = -0.60,
) -> list[dict[str, Any]]:
    strategy = StrategyEngine(
        buy_threshold=buy_threshold,
        sell_threshold=sell_threshold,
    )
    engine = BacktestEngine(
        strategy=strategy,
        initial_capital=initial_capital,
        fee_pct=fee_pct,
        slippage_pct=slippage_pct,
        stop_loss_atr=stop_loss_atr,
        take_profit_atr=take_profit_atr,
    )

    simulated: list[dict[str, Any]] = []
    round_trip_fee_rate = 2.0 * float(fee_pct) / 100.0

    for symbol in sorted(candles_by_symbol):
        raw_df = candles_by_symbol[symbol]
        if raw_df.empty:
            continue
        try:
            features_df = calculate_indicators(raw_df.copy())
            bt_result = engine.run(symbol, features_df)
        except (ValueError, TypeError, KeyError):
            continue

        for trade in bt_result.trades:
            pnl_amount = float(trade.pnl_amount)
            pnl_pct = float(trade.pnl_pct)
            if abs(pnl_pct) > 1e-9:
                implied_notional = abs(pnl_amount / (pnl_pct / 100.0))
            else:
                implied_notional = float(initial_capital)
            est_fee = implied_notional * round_trip_fee_rate

            simulated.append(
                {
                    "symbol": str(trade.symbol).strip().upper(),
                    "side": str(trade.side).strip().upper(),
                    "entry_time": trade.entry_time,
                    "exit_time": trade.exit_time,
                    "entry_price": _to_float(getattr(trade, "entry_price", None)),
                    "exit_price": _to_float(getattr(trade, "exit_price", None)),
                    "pnl": pnl_amount,
                    "pnl_pct": pnl_pct,
                    "fee": float(est_fee),
                    "exit_reason": str(getattr(trade, "exit_reason", "unknown") or "unknown"),
                    "_source": "backtest",
                }
            )
    return simulated


def _classify_loser_failure_mode(mfe_atr: float) -> str:
    if mfe_atr < 0.5:
        return "LATE_ENTRY_OR_IMMEDIATE_ADVERSE"
    if mfe_atr >= 1.0:
        return "PROFIT_GIVEBACK_REVERSAL"
    return "MODERATE_CHOP_LOSS"


def compute_trade_excursions(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    trades: Sequence[Mapping[str, Any]],
    *,
    regime_config: RegimeConfig | None = None,
) -> list[dict[str, Any]]:
    """Compute causal entry regime/ATR and intra-trade MAE/MFE per closed trade."""
    parsed: list[tuple[datetime, str, int, Mapping[str, Any]]] = []
    for idx, rec in enumerate(trades):
        entry_dt = _parse_timestamp(rec.get("entry_time"))
        if entry_dt is None:
            continue
        sym = str(rec.get("symbol") or "").strip().upper()
        parsed.append((entry_dt, sym, idx, rec))
    parsed.sort(key=lambda item: (item[0], item[1], item[2]))

    excursions: list[dict[str, Any]] = []
    for entry_dt, _, _, rec in parsed:
        symbol = str(rec.get("symbol") or "").strip().upper()
        side = str(rec.get("side") or "").strip().upper()
        exit_dt = _parse_timestamp(rec.get("exit_time"))
        pnl = _to_float(rec.get("pnl"))
        fee = _to_float(rec.get("fee")) or 0.0
        exit_reason = str(rec.get("exit_reason") or "unknown").strip().lower()
        source_tag = str(rec.get("_source") or "journal")

        if side not in ("LONG", "SHORT") or exit_dt is None or pnl is None:
            continue
        if exit_dt < entry_dt:
            continue

        candles_df = candles_by_symbol.get(symbol)
        if candles_df is None or candles_df.empty:
            continue

        # Strict causal prefix (< entry_time) for regime and entry ATR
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

        # Intra-trade candle window [entry_time, exit_time]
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

        highs = window["high"].to_numpy(dtype=float)
        lows = window["low"].to_numpy(dtype=float)

        if side == "LONG":
            peak_idx = int(np.argmax(highs))
            trough_idx = int(np.argmin(lows))
            fav_price = max(float(highs[peak_idx]), entry_price)
            adv_price = min(float(lows[trough_idx]), entry_price)
            mfe_pct = ((fav_price - entry_price) / entry_price) * 100.0
            mae_pct = ((entry_price - adv_price) / entry_price) * 100.0
            realized_ret_pct = ((exit_price - entry_price) / entry_price) * 100.0
            bars_to_mfe = peak_idx + 1
            bars_to_mae = trough_idx + 1
        else:
            trough_idx = int(np.argmin(lows))
            peak_idx = int(np.argmax(highs))
            fav_price = min(float(lows[trough_idx]), entry_price)
            adv_price = max(float(highs[peak_idx]), entry_price)
            mfe_pct = ((entry_price - fav_price) / entry_price) * 100.0
            mae_pct = ((adv_price - entry_price) / entry_price) * 100.0
            realized_ret_pct = ((entry_price - exit_price) / entry_price) * 100.0
            bars_to_mfe = trough_idx + 1
            bars_to_mae = peak_idx + 1

        mfe_atr = float(mfe_pct / entry_atr_pct)
        mae_atr = float(mae_pct / entry_atr_pct)
        realized_atr = float(realized_ret_pct / entry_atr_pct)
        giveback_atr = float(max(0.0, mfe_atr - max(0.0, realized_atr)))
        capture_ratio: float | None = (
            float(realized_ret_pct / mfe_pct) if mfe_pct > 1e-9 else None
        )

        is_win = pnl > 0.0
        failure_mode = None if is_win else _classify_loser_failure_mode(mfe_atr)

        excursions.append(
            {
                "symbol": symbol,
                "side": side,
                "source": source_tag,
                "regime": str(snapshot.regime),
                "entry_time": entry_dt.isoformat(),
                "exit_time": exit_dt.isoformat(),
                "exit_reason": exit_reason,
                "holding_bars": int(len(window)),
                "bars_to_mfe": int(bars_to_mfe),
                "bars_to_mae": int(bars_to_mae),
                "entry_price": float(entry_price),
                "exit_price": float(exit_price),
                "entry_atr_pct": entry_atr_pct,
                "realized_return_pct": float(realized_ret_pct),
                "mfe_pct": float(mfe_pct),
                "mae_pct": float(mae_pct),
                "mfe_atr": mfe_atr,
                "mae_atr": mae_atr,
                "giveback_atr": giveback_atr,
                "capture_ratio": capture_ratio,
                "pnl": float(pnl),
                "fee": float(fee),
                "is_win": is_win,
                "failure_mode": failure_mode,
            }
        )

    return excursions


def _summarize_excursion_cohort(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    count = len(rows)
    if count == 0:
        return {
            "trades": 0,
            "wins": 0,
            "win_rate": None,
            "total_pnl": 0.0,
            "total_fee": 0.0,
            "avg_pnl": None,
            "avg_holding_bars": None,
            "avg_mfe_pct": None,
            "avg_mae_pct": None,
            "avg_mfe_atr": None,
            "median_mfe_atr": None,
            "avg_mae_atr": None,
            "median_mae_atr": None,
            "edge_ratio": None,
            "avg_giveback_atr": None,
            "avg_winner_capture_ratio": None,
            "losers_mfe_ge_1atr_pct": None,
            "losers_mfe_ge_1_5atr_pct": None,
        }

    wins = sum(1 for r in rows if bool(r["is_win"]))
    total_pnl = float(sum(float(r["pnl"]) for r in rows))
    total_fee = float(sum(float(r["fee"]) for r in rows))
    mfe_atrs = np.array([float(r["mfe_atr"]) for r in rows], dtype=float)
    mae_atrs = np.array([float(r["mae_atr"]) for r in rows], dtype=float)
    avg_mfe_atr = float(np.mean(mfe_atrs))
    avg_mae_atr = float(np.mean(mae_atrs))
    edge_ratio: float | None = (
        float(avg_mfe_atr / avg_mae_atr) if avg_mae_atr > 1e-12 else None
    )

    win_captures = [
        float(r["capture_ratio"])
        for r in rows
        if bool(r["is_win"]) and r.get("capture_ratio") is not None
    ]
    losers = [r for r in rows if not bool(r["is_win"])]
    if losers:
        losers_ge_1 = float(
            sum(1 for r in losers if float(r["mfe_atr"]) >= 1.0) / len(losers)
        )
        losers_ge_1_5 = float(
            sum(1 for r in losers if float(r["mfe_atr"]) >= 1.5) / len(losers)
        )
    else:
        losers_ge_1 = None
        losers_ge_1_5 = None

    return {
        "trades": count,
        "wins": wins,
        "win_rate": float(wins / count),
        "total_pnl": total_pnl,
        "total_fee": total_fee,
        "avg_pnl": float(total_pnl / count),
        "avg_holding_bars": float(np.mean([float(r["holding_bars"]) for r in rows])),
        "avg_mfe_pct": float(np.mean([float(r["mfe_pct"]) for r in rows])),
        "avg_mae_pct": float(np.mean([float(r["mae_pct"]) for r in rows])),
        "avg_mfe_atr": avg_mfe_atr,
        "median_mfe_atr": float(np.median(mfe_atrs)),
        "avg_mae_atr": avg_mae_atr,
        "median_mae_atr": float(np.median(mae_atrs)),
        "edge_ratio": edge_ratio,
        "avg_giveback_atr": float(np.mean([float(r["giveback_atr"]) for r in rows])),
        "avg_winner_capture_ratio": (
            float(np.mean(win_captures)) if win_captures else None
        ),
        "losers_mfe_ge_1atr_pct": losers_ge_1,
        "losers_mfe_ge_1_5atr_pct": losers_ge_1_5,
    }


def _summarize_loser_diagnosis(excursions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    losers = [r for r in excursions if not bool(r["is_win"])]
    total_losers = len(losers)
    modes = (
        "LATE_ENTRY_OR_IMMEDIATE_ADVERSE",
        "MODERATE_CHOP_LOSS",
        "PROFIT_GIVEBACK_REVERSAL",
    )
    breakdown: list[dict[str, Any]] = []
    for mode in modes:
        subset = [r for r in losers if r.get("failure_mode") == mode]
        breakdown.append(
            {
                "mode": mode,
                "trades": len(subset),
                "share_of_losers": (
                    float(len(subset) / total_losers) if total_losers > 0 else 0.0
                ),
                "total_pnl": float(sum(float(r["pnl"]) for r in subset)),
                "avg_mfe_atr": (
                    float(np.mean([float(r["mfe_atr"]) for r in subset]))
                    if subset
                    else None
                ),
                "avg_mae_atr": (
                    float(np.mean([float(r["mae_atr"]) for r in subset]))
                    if subset
                    else None
                ),
                "avg_holding_bars": (
                    float(np.mean([float(r["holding_bars"]) for r in subset]))
                    if subset
                    else None
                ),
            }
        )
    return {
        "total_losers": total_losers,
        "breakdown": breakdown,
    }


def _assemble_excursion_report(
    *,
    candles_by_symbol: Mapping[str, pd.DataFrame],
    excursions: list[dict[str, Any]],
    timeframe: str,
    trade_source: TradeSource,
    total_candidate_trades: int,
) -> dict[str, Any]:
    winners = [r for r in excursions if bool(r["is_win"])]
    losers = [r for r in excursions if not bool(r["is_win"])]

    # Group by (regime, side)
    rs_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in excursions:
        rs_groups.setdefault((row["regime"], row["side"]), []).append(row)
    by_regime_side = [
        {"regime": reg, "side": side, **_summarize_excursion_cohort(rows)}
        for (reg, side), rows in sorted(rs_groups.items())
    ]
    by_regime_side.sort(
        key=lambda item: (-float(item["total_pnl"]), item["regime"], item["side"])
    )

    # Group by exit_reason
    exit_groups: dict[str, list[dict[str, Any]]] = {}
    for row in excursions:
        exit_groups.setdefault(row["exit_reason"], []).append(row)
    by_exit_reason = [
        {"exit_reason": reason, **_summarize_excursion_cohort(rows)}
        for reason, rows in sorted(exit_groups.items())
    ]
    by_exit_reason.sort(key=lambda item: (-int(item["trades"]), item["exit_reason"]))

    return {
        "advisory_only": True,
        "execution_authority": "none",
        "timeframe": timeframe,
        "trade_source": trade_source,
        "candle_counts": {
            sym: int(len(df)) for sym, df in sorted(candles_by_symbol.items())
        },
        "total_candidate_trades": int(total_candidate_trades),
        "analyzed_trades": len(excursions),
        "overall": _summarize_excursion_cohort(excursions),
        "winners": _summarize_excursion_cohort(winners),
        "losers": _summarize_excursion_cohort(losers),
        "loser_diagnosis": _summarize_loser_diagnosis(excursions),
        "by_regime_side": by_regime_side,
        "by_exit_reason": by_exit_reason,
        "trades": excursions,
    }


def build_excursion_audit_from_candles(
    candles_by_symbol: Mapping[str, pd.DataFrame],
    *,
    timeframe: str = "1h",
    regime_config: RegimeConfig | None = None,
    backtest_initial_capital: float = 10_000.0,
    backtest_fee_pct: float = 0.10,
    backtest_slippage_pct: float = 0.05,
    backtest_stop_loss_atr: float | None = 1.5,
    backtest_take_profit_atr: float | None = 3.0,
    strategy_buy_threshold: float = 0.60,
    strategy_sell_threshold: float = -0.60,
) -> dict[str, Any]:
    """Pure in-memory, DB-free MAE/MFE trade excursion audit."""
    normalized = _normalize_in_memory_candles(candles_by_symbol)
    trades = _simulate_backtest_trades_with_prices(
        normalized,
        initial_capital=backtest_initial_capital,
        fee_pct=backtest_fee_pct,
        slippage_pct=backtest_slippage_pct,
        stop_loss_atr=backtest_stop_loss_atr,
        take_profit_atr=backtest_take_profit_atr,
        buy_threshold=strategy_buy_threshold,
        sell_threshold=strategy_sell_threshold,
    )
    excursions = compute_trade_excursions(
        normalized,
        trades,
        regime_config=regime_config,
    )
    return _assemble_excursion_report(
        candles_by_symbol=normalized,
        excursions=excursions,
        timeframe=timeframe,
        trade_source="backtest",
        total_candidate_trades=len(trades),
    )


def build_excursion_audit_from_db(
    db_path: str | Path | None = "data/atlas.db",
    *,
    timeframe: str = "5m",
    trade_source: TradeSource = "backtest",
    history_files: Sequence[str | Path] | None = None,
    regime_config: RegimeConfig | None = None,
    backtest_initial_capital: float = 10_000.0,
    backtest_fee_pct: float = 0.10,
    backtest_slippage_pct: float = 0.05,
    backtest_stop_loss_atr: float | None = 1.5,
    backtest_take_profit_atr: float | None = 3.0,
    strategy_buy_threshold: float = 0.60,
    strategy_sell_threshold: float = -0.60,
) -> dict[str, Any]:
    """Strictly read-only offline MAE/MFE excursion audit from files or SQLite."""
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
                initial_capital=backtest_initial_capital,
                fee_pct=backtest_fee_pct,
                slippage_pct=backtest_slippage_pct,
                stop_loss_atr=backtest_stop_loss_atr,
                take_profit_atr=backtest_take_profit_atr,
                buy_threshold=strategy_buy_threshold,
                sell_threshold=strategy_sell_threshold,
            )
        )

    excursions = compute_trade_excursions(
        candles,
        trades,
        regime_config=regime_config,
    )
    return _assemble_excursion_report(
        candles_by_symbol=candles,
        excursions=excursions,
        timeframe=timeframe,
        trade_source=trade_source,
        total_candidate_trades=len(trades),
    )


def _fmt_pct(val: Any) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val) * 100.0:.1f}%"
    return "n/a"


def _fmt_num(val: Any, digits: int = 2) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f"{float(val):.{digits}f}"
    return "n/a"


def format_excursion_audit_markdown(report: Mapping[str, Any]) -> str:
    candles = report.get("candle_counts") or {}
    candle_str = ", ".join(f"{k}={v}" for k, v in sorted(candles.items())) or "none"

    lines = [
        "# ATLAS Offline Trade Excursion (MAE / MFE) Audit",
        "",
        f"Timeframe: `{report['timeframe']}` | Source: `{report['trade_source']}` | "
        f"Analyzed Trades: **{report['analyzed_trades']}** / {report['total_candidate_trades']} | "
        f"Candles: `{candle_str}`",
        "",
        "> Strictly read-only offline research report (`execution_authority: none`). "
        "No orders are issued and no risk, broker, or strategy parameters are modified.",
        "",
        "## 1. Overall Excursion Profile (All vs. Winners vs. Losers)",
        "",
        "| Cohort | Trades | Win Rate | Avg Hold (Bars) | Avg MFE (ATR) | Avg MAE (ATR) | E-Ratio (MFE/MAE) | Avg Giveback (ATR) | Total PnL |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, key in (
        ("All Analyzed", "overall"),
        ("Winners Only", "winners"),
        ("Losers Only", "losers"),
    ):
        c = report[key]
        lines.append(
            f"| {label} | {c['trades']} | {_fmt_pct(c['win_rate'])} | "
            f"{_fmt_num(c['avg_holding_bars'], 1)} | {_fmt_num(c['avg_mfe_atr'])} | "
            f"{_fmt_num(c['avg_mae_atr'])} | {_fmt_num(c['edge_ratio'])} | "
            f"{_fmt_num(c['avg_giveback_atr'])} | {_fmt_num(c['total_pnl'])} |"
        )

    diag = report["loser_diagnosis"]
    overall = report["overall"]
    lines.extend(
        [
            "",
            "## 2. Losing Trade Failure Diagnosis (Late Entry vs. Profit Giveback)",
            "",
            f"- Total Losing Trades: **{diag['total_losers']}** | "
            f"Losers reaching MFE >= 1.0 ATR: **{_fmt_pct(overall['losers_mfe_ge_1atr_pct'])}** | "
            f"Losers reaching MFE >= 1.5 ATR: **{_fmt_pct(overall['losers_mfe_ge_1_5atr_pct'])}**",
            "",
            "| Failure Mode | Trades | Share of Losers | Avg MFE (ATR) | Avg MAE (ATR) | Avg Hold (Bars) | Total PnL |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in diag["breakdown"]:
        lines.append(
            f"| `{row['mode']}` | {row['trades']} | {_fmt_pct(row['share_of_losers'])} | "
            f"{_fmt_num(row['avg_mfe_atr'])} | {_fmt_num(row['avg_mae_atr'])} | "
            f"{_fmt_num(row['avg_holding_bars'], 1)} | {_fmt_num(row['total_pnl'])} |"
        )

    lines.extend(
        [
            "",
            "## 3. Regime x Side Excursion & Edge Ratio Matrix",
            "",
            "| Regime | Side | Trades | Win Rate | Avg MFE (ATR) | Avg MAE (ATR) | E-Ratio | Avg Hold | Losers MFE>=1 ATR | Total PnL |",
            "| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    rs_rows = report.get("by_regime_side") or []
    if rs_rows:
        for row in rs_rows:
            lines.append(
                f"| {row['regime']} | {row['side']} | {row['trades']} | {_fmt_pct(row['win_rate'])} | "
                f"{_fmt_num(row['avg_mfe_atr'])} | {_fmt_num(row['avg_mae_atr'])} | "
                f"{_fmt_num(row['edge_ratio'])} | {_fmt_num(row['avg_holding_bars'], 1)} | "
                f"{_fmt_pct(row['losers_mfe_ge_1atr_pct'])} | {_fmt_num(row['total_pnl'])} |"
            )
    else:
        lines.append("| (none) | - | 0 | n/a | n/a | n/a | n/a | n/a | n/a | 0.00 |")

    lines.extend(
        [
            "",
            "## 4. Excursion by Exit Reason",
            "",
            "| Exit Reason | Trades | Win Rate | Avg MFE (ATR) | Avg MAE (ATR) | E-Ratio | Avg Hold | Total PnL |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    exit_rows = report.get("by_exit_reason") or []
    if exit_rows:
        for row in exit_rows:
            lines.append(
                f"| `{row['exit_reason']}` | {row['trades']} | {_fmt_pct(row['win_rate'])} | "
                f"{_fmt_num(row['avg_mfe_atr'])} | {_fmt_num(row['avg_mae_atr'])} | "
                f"{_fmt_num(row['edge_ratio'])} | {_fmt_num(row['avg_holding_bars'], 1)} | "
                f"{_fmt_num(row['total_pnl'])} |"
            )
    else:
        lines.append("| (none) | 0 | n/a | n/a | n/a | n/a | n/a | 0.00 |")

    lines.append("")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.excursion_audit",
        description="ATLAS strictly read-only offline MAE/MFE trade excursion audit.",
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
        help="Trade source (defaults to backtest).",
    )
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format.")
    parser.add_argument("--output", default=None, help="Optional output file path (.md or .json); refuses DB suffixes.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    effective_source: TradeSource = args.source if args.source is not None else "backtest"
    report = build_excursion_audit_from_db(
        db_path=args.db,
        timeframe=args.timeframe,
        trade_source=effective_source,
        history_files=args.history_files,
    )
    rendered = (
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json"
        else format_excursion_audit_markdown(report)
    )
    if args.output:
        out_path = Path(args.output)
        if out_path.suffix.lower() in FORBIDDEN_DB_SUFFIXES:
            raise ValueError(f"refusing to write excursion audit into database path: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
