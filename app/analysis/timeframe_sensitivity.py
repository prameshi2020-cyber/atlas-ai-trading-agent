"""Standalone, strictly read-only multi-timeframe resampling evaluator.

Loads stored ``1m`` candles from ``market_candles`` through a SQLite
read-only URI connection (``file:...?mode=ro``, ``uri=True``) —
reusing :func:`app.analysis.atr_sensitivity.load_candles_readonly` —
resamples them to each target timeframe with proper OHLCV
aggregation (``open='first'``, ``high='max'``, ``low='min'``,
``close='last'``, ``volume='sum'``), dropping incomplete or NaN
bars, then replays each resampled series through the offline
:class:`app.analysis.backtest.BacktestEngine` using the same
period/fee approach as :mod:`app.analysis.atr_sensitivity`
(default fast/slow 9/21, ``atr_period=14``, ``fee_rate=0.001``
converted to the engine's percent-based ``fee_pct``). The source
database is never modified and no orders are issued.
"""

from __future__ import annotations

import argparse
import math
import re
import json
from pathlib import Path
from typing import Any

import pandas as pd

from app.analysis.atr_sensitivity import (
    DEFAULT_SYMBOLS,
    _build_features,
    _summarize_result,
    _validate_periods,
    load_candles_readonly,
)
from app.analysis.backtest import BacktestEngine
from app.analysis.indicators import drop_warmup_rows
from app.analysis.strategy import StrategyEngine as AnalysisStrategyEngine

__all__ = [
    "DEFAULT_TIMEFRAMES",
    "format_timeframe_sensitivity_markdown",
    "main",
    "resample_candles",
    "run_timeframe_sensitivity",
]

DEFAULT_TIMEFRAMES: tuple[str, ...] = ("1m", "5m", "15m")
_SOURCE_TIMEFRAME = "1m"
_TIMEFRAME_RE = re.compile(r"^(\d+)\s*(min|m|h)$", re.IGNORECASE)


def _parse_timeframe(timeframe: str) -> tuple[str, int, str]:
    """Parse a timeframe label into (pandas_freq, bucket_minutes, canonical).

    Accepts ATLAS labels (``1m``, ``5m``, ``15m``, ``30m``, ``1h``)
    and pandas-style minute labels (``1min``, ``5min``, ``15min``,
    ``30min``, ``60min``).
    """
    if not isinstance(timeframe, str) or not timeframe.strip():
        raise ValueError("timeframe must be a non-empty string")
    match = _TIMEFRAME_RE.match(timeframe.strip())
    if match is None:
        raise ValueError(
            f"unsupported timeframe {timeframe!r}; expected forms like "
            f"'1m', '5m', '15m', '30m', '1h', '1min', '5min', '15min'"
        )
    value = int(match.group(1))
    unit = match.group(2).lower()
    if value <= 0:
        raise ValueError("timeframe value must be greater than zero")
    minutes = value * 60 if unit == "h" else value
    freq = f"{minutes}min"
    if minutes < 60:
        canonical = f"{minutes}m"
    elif minutes % 60 == 0:
        canonical = f"{minutes // 60}h"
    else:
        canonical = f"{minutes}m"
    return freq, minutes, canonical


def resample_candles(frame: pd.DataFrame, target_timeframe: str) -> pd.DataFrame:
    """Resample 1m OHLCV candles into complete target-timeframe bars.

    Aggregation is ``open='first'``, ``high='max'``, ``low='min'``,
    ``close='last'``, ``volume='sum'`` over left-labeled time
    buckets. Buckets that do not contain a full set of 1m bars for
    the target width, or that contain any NaN OHLCV value, are
    dropped. Returns a chronologically sorted DataFrame with
    columns ``timestamp, open, high, low, close, volume``.
    """
    freq, minutes, _canonical = _parse_timeframe(target_timeframe)
    columns = ["timestamp", "open", "high", "low", "close", "volume"]
    if frame is None or len(frame) == 0:
        return pd.DataFrame(columns=columns)

    work = frame.copy()
    work["timestamp"] = pd.to_datetime(work["timestamp"], utc=True)
    work = work.sort_values("timestamp").reset_index(drop=True)

    if minutes == 1:
        result = work[columns].dropna(subset=["open", "high", "low", "close", "volume"])
        return result.reset_index(drop=True)

    indexed = work.set_index("timestamp")
    grouped = indexed.resample(freq, closed="left", label="left")
    aggregated = grouped.agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )
    counts = grouped.size()
    complete = counts[counts == minutes].index
    result = aggregated.loc[aggregated.index.intersection(complete)]
    result = result.dropna(subset=["open", "high", "low", "close", "volume"])
    result = result.reset_index()
    return result[columns].sort_values("timestamp").reset_index(drop=True)


def _zero_row(symbol: str, timeframe: str, bars: int, avg_atr: float | None) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "bars": int(bars),
        "trades": 0,
        "win_rate": 0.0,
        "net_pnl": 0.0,
        "total_fees": 0.0,
        "gross_pnl": 0.0,
        "max_drawdown": 0.0,
        "avg_atr": avg_atr,
    }


def run_timeframe_sensitivity(
    db_path: str | Path = "data/atlas.db",
    symbols: str | list[str] | tuple[str, ...] | None = None,
    timeframes: str | list[str] | tuple[str, ...] | None = None,
    fast_period: int = 9,
    slow_period: int = 21,
    atr_period: int = 14,
    fee_rate: float = 0.001,
    initial_capital: float = 10_000.0,
) -> dict[str, Any]:
    """Backtest stored 1m candles resampled to each target timeframe.

    Returns run metadata plus one row per (symbol, timeframe) with
    ``bars`` (complete resampled bars), ``trades``, ``win_rate``
    (fraction), ``net_pnl``, ``total_fees``, ``gross_pnl``,
    ``max_drawdown`` (percent), and ``avg_atr`` (mean warmed-up
    ATR(14) in price units on that timeframe). Symbols/timeframes
    with too few warmed-up bars yield zeroed rows with the true bar
    count preserved.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    _validate_periods(fast_period, slow_period, atr_period)
    if (
        isinstance(fee_rate, bool)
        or not isinstance(fee_rate, (int, float))
        or not math.isfinite(float(fee_rate))
        or float(fee_rate) < 0.0
    ):
        raise ValueError("fee_rate must be a finite number >= 0")
    if (
        isinstance(initial_capital, bool)
        or not isinstance(initial_capital, (int, float))
        or not math.isfinite(float(initial_capital))
        or float(initial_capital) <= 0.0
    ):
        raise ValueError("initial_capital must be a finite number > 0")

    if symbols is None:
        symbol_list = list(DEFAULT_SYMBOLS)
    elif isinstance(symbols, str):
        symbol_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    else:
        symbol_list = [str(s).strip().upper() for s in symbols if str(s).strip()]
    if not symbol_list:
        raise ValueError("at least one symbol is required")

    if timeframes is None:
        timeframe_list = list(DEFAULT_TIMEFRAMES)
    elif isinstance(timeframes, str):
        timeframe_list = [t.strip() for t in timeframes.split(",") if t.strip()]
    else:
        timeframe_list = [str(t).strip() for t in timeframes if str(t).strip()]
    if not timeframe_list:
        raise ValueError("at least one timeframe is required")

    # Parse/validate all labels up front and de-duplicate by canonical form.
    parsed: dict[str, tuple[str, int]] = {}
    for label in timeframe_list:
        freq, _minutes, canonical = _parse_timeframe(label)
        parsed[canonical] = (freq, _minutes)
    ordered_timeframes = list(parsed)  # insertion order, canonical labels

    fee_pct = float(fee_rate) * 100.0
    results: list[dict[str, Any]] = []

    for symbol in symbol_list:
        candles_1m = load_candles_readonly(path, symbol, _SOURCE_TIMEFRAME)
        for canonical in ordered_timeframes:
            resampled = resample_candles(candles_1m, canonical)
            bars = len(resampled)

            if bars == 0:
                results.append(_zero_row(symbol, canonical, 0, None))
                continue

            featured = _build_features(
                resampled,
                fast_period=fast_period,
                slow_period=slow_period,
                atr_period=atr_period,
            )
            warmed = drop_warmup_rows(featured)
            if warmed["atr_14"].empty:
                avg_atr = None
            else:
                mean_atr = float(warmed["atr_14"].mean())
                avg_atr = mean_atr if math.isfinite(mean_atr) else None

            if len(warmed) < 3:
                results.append(_zero_row(symbol, canonical, bars, avg_atr))
                continue

            engine = BacktestEngine(
                AnalysisStrategyEngine(),
                initial_capital=float(initial_capital),
                fee_pct=fee_pct,
            )
            result = engine.run(symbol=symbol, features=featured)
            row = _summarize_result(result, fee_pct=fee_pct, avg_atr=avg_atr)
            row["timeframe"] = canonical
            row["bars"] = int(bars)
            results.append(row)

    return {
        "db_path": str(db_path),
        "source_timeframe": _SOURCE_TIMEFRAME,
        "timeframes": ordered_timeframes,
        "fast_period": int(fast_period),
        "slow_period": int(slow_period),
        "atr_period": int(atr_period),
        "fee_rate": float(fee_rate),
        "initial_capital": float(initial_capital),
        "results": results,
    }


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    return "n/a"


def _fmt_atr(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.4f}"
    return "n/a"


def format_timeframe_sensitivity_markdown(payload: dict[str, Any]) -> str:
    """Format a ``run_timeframe_sensitivity`` payload as a table."""
    lines = [
        "# ATLAS Multi-Timeframe Sensitivity",
        "",
        f"Database: `{payload.get('db_path', '')}` (read-only) | "
        f"Source timeframe: `{payload.get('source_timeframe', '1m')}` | "
        f"Fast/slow: "
        f"{payload.get('fast_period')}/{payload.get('slow_period')} | "
        f"ATR period: {payload.get('atr_period')} | "
        f"Fee rate: {payload.get('fee_rate')}",
        "",
        "| Symbol | Timeframe | Bars | Trades | Win rate | Net PnL | Total fees | Gross PnL | Max drawdown % | Avg ATR |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in payload.get("results", []):
        win_rate = row.get("win_rate")
        win_rate_text = (
            f"{float(win_rate) * 100.0:.2f}%"
            if isinstance(win_rate, (int, float))
            and not isinstance(win_rate, bool)
            else "n/a"
        )
        lines.append(
            "| {symbol} | {timeframe} | {bars} | {trades} | {win_rate} | "
            "{net} | {fees} | {gross} | {drawdown} | {avg_atr} |".format(
                symbol=row.get("symbol", ""),
                timeframe=row.get("timeframe", ""),
                bars=row.get("bars", 0),
                trades=row.get("trades", 0),
                win_rate=win_rate_text,
                net=_fmt_money(row.get("net_pnl")),
                fees=_fmt_money(row.get("total_fees")),
                gross=_fmt_money(row.get("gross_pnl")),
                drawdown=_fmt_money(row.get("max_drawdown")),
                avg_atr=_fmt_atr(row.get("avg_atr")),
            )
        )
    lines.extend(
        [
            "",
            "> Read-only offline evaluation on complete resampled bars "
            "only. No orders are issued and the source database was "
            "not modified.",
            "",
        ]
    )
    return "\n".join(lines)


def _parse_symbols(raw: str) -> list[str]:
    symbols = [s.strip().upper() for s in raw.split(",") if s.strip()]
    if not symbols:
        raise ValueError("--symbols must specify at least one symbol")
    return symbols


def _parse_timeframes(raw: str) -> list[str]:
    labels = [t.strip() for t in raw.split(",") if t.strip()]
    if not labels:
        raise ValueError("--timeframes must specify at least one timeframe")
    return labels


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.timeframe_sensitivity",
        description=(
            "Read-only multi-timeframe resampling backtest "
            "evaluation over stored 1m market_candles."
        ),
    )
    parser.add_argument(
        "--db",
        default="data/atlas.db",
        help="Path to the ATLAS SQLite database (read-only; default: data/atlas.db).",
    )
    parser.add_argument(
        "--symbols",
        default=",".join(DEFAULT_SYMBOLS),
        help="Comma-separated symbols (default: BTCUSDT,ETHUSDT,SOLUSDT).",
    )
    parser.add_argument(
        "--timeframes",
        default=",".join(DEFAULT_TIMEFRAMES),
        help="Comma-separated target timeframes (default: 1m,5m,15m).",
    )
    parser.add_argument(
        "--fast",
        type=int,
        default=9,
        help="Fast EMA period (default: 9).",
    )
    parser.add_argument(
        "--slow",
        type=int,
        default=21,
        help="Slow EMA period (default: 21).",
    )
    parser.add_argument(
        "--atr-period",
        type=int,
        default=14,
        help="ATR period (default: 14).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print deterministic JSON instead of the Markdown table.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns a process exit code."""
    args = _build_parser().parse_args(argv)
    payload = run_timeframe_sensitivity(
        db_path=args.db,
        symbols=_parse_symbols(args.symbols),
        timeframes=_parse_timeframes(args.timeframes),
        fast_period=args.fast,
        slow_period=args.slow,
        atr_period=args.atr_period,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_timeframe_sensitivity_markdown(payload), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
