"""Standalone, strictly read-only ATR threshold sensitivity evaluator.

Reads historical candles from ``market_candles`` through a SQLite
read-only URI connection (``file:...?mode=ro``, ``uri=True``) — the
same convention as :mod:`app.analysis.report_exporter` — and replays
them through the offline :class:`app.analysis.backtest.BacktestEngine`
once per ``minimum_atr`` threshold, per symbol. The source database
is never modified and no orders are issued.

Unit verification (why thresholds are absolute price units):
``minimum_atr`` lives on the live
:class:`app.strategy.engine.StrategyEngine`, which computes ATR as
the mean true range in *price units*
(:func:`app.strategy.indicators.calculate_atr`) and returns FLAT
when ``atr < minimum_atr``. The thresholds swept here therefore use
the exact same price-unit semantics — a threshold of ``20.0`` means
"only trade when ATR(14) >= 20.0 price units", not basis points.
The DataFrame-based ``app.analysis.strategy.StrategyEngine`` used by
``BacktestEngine`` has no ATR gate, so it is wrapped with a delegate
that reproduces the live engine's gate (HOLD below threshold).

``maximum_position_pct`` is carried for parity with the live risk
configuration and validated, but ``BacktestEngine`` compounds full
capital on every trade and exposes no position-size hook, so the
value is reported in the metadata without altering backtest dollar
results. ``fee_rate`` is a fraction (``0.001``) and is converted to
``BacktestEngine``'s percent-based ``fee_pct`` (``0.1``).
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pandas as pd

from app.analysis.backtest import BacktestEngine, BacktestResult
from app.analysis.indicators import calculate_indicators, drop_warmup_rows
from app.analysis.strategy import Signal
from app.analysis.strategy import StrategyEngine as AnalysisStrategyEngine

__all__ = [
    "DEFAULT_MINIMUM_ATR_THRESHOLDS",
    "DEFAULT_SYMBOLS",
    "build_atr_sensitivity_table",
    "format_atr_sensitivity_markdown",
    "load_candles_readonly",
    "main",
    "run_atr_sensitivity",
]

DEFAULT_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
DEFAULT_MINIMUM_ATR_THRESHOLDS: tuple[float, ...] = (0.0, 5.0, 10.0, 20.0)

_CANDLE_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]


def _read_only_uri(db_path: Path) -> str:
    """Build a SQLite ``mode=ro`` URI with percent-encoded specials."""
    abs_path = db_path.resolve()
    posix_path = abs_path.as_posix()
    if posix_path.startswith("//?/"):
        posix_path = posix_path[4:]
    quoted = quote(posix_path, safe="/:")
    return f"file:{quoted}?mode=ro"


def load_candles_readonly(
    db_path: str | Path,
    symbol: str,
    timeframe: str = "1m",
) -> pd.DataFrame:
    """Load OHLCV candles for one symbol/timeframe, read-only.

    Returns a chronologically sorted DataFrame with columns
    ``timestamp, open, high, low, close, volume`` (empty frame with
    those columns when the table or symbol data is absent).
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")

    conn = sqlite3.connect(_read_only_uri(path), uri=True)
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "market_candles" not in tables:
            return pd.DataFrame(columns=_CANDLE_COLUMNS)
        rows = conn.execute(
            """
            SELECT timestamp, open, high, low, close, volume
            FROM market_candles
            WHERE symbol = ? AND timeframe = ?
            ORDER BY timestamp ASC
            """,
            (str(symbol), str(timeframe)),
        ).fetchall()
    finally:
        conn.close()

    frame = pd.DataFrame(rows, columns=_CANDLE_COLUMNS)
    if frame.empty:
        return frame
    for column in ("open", "high", "low", "close", "volume"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna(subset=["open", "high", "low", "close", "volume"])
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    frame = (
        frame.sort_values("timestamp").reset_index(drop=True)[_CANDLE_COLUMNS]
    )
    return frame


class _MinimumAtrStrategy:
    """Wrap the analysis strategy with the live engine's ATR gate.

    Mirrors ``app.strategy.engine.StrategyEngine``: when the latest
    ATR(14) — in price units — is below ``minimum_atr``, abstain with
    HOLD instead of delegating, so no new entry (or reversal) is fed
    to ``BacktestEngine`` in low-volatility conditions.
    """

    def __init__(self, delegate: AnalysisStrategyEngine, minimum_atr: float) -> None:
        if (
            isinstance(minimum_atr, bool)
            or not isinstance(minimum_atr, (int, float))
            or not math.isfinite(float(minimum_atr))
            or float(minimum_atr) < 0.0
        ):
            raise ValueError("minimum_atr must be non-negative")
        self._delegate = delegate
        self.minimum_atr = float(minimum_atr)

    def generate_signal(self, symbol: str, features: pd.DataFrame) -> Signal:
        if self.minimum_atr > 0.0 and not features.empty:
            atr_value = features.iloc[-1]["atr_14"]
            if pd.isna(atr_value) or float(atr_value) < self.minimum_atr:
                atr_text = "NaN" if pd.isna(atr_value) else f"{float(atr_value):.4f}"
                return Signal(
                    symbol=symbol,
                    action="HOLD",
                    score=0.0,
                    confidence=0.0,
                    reasons=[
                        f"ATR below minimum threshold ({atr_text} < "
                        f"{self.minimum_atr})"
                    ],
                )
        return self._delegate.generate_signal(symbol=symbol, features=features)


def _validate_periods(fast_period: int, slow_period: int, atr_period: int) -> None:
    if fast_period <= 0 or slow_period <= 0 or atr_period <= 0:
        raise ValueError("fast_period, slow_period and atr_period must be > 0")
    if fast_period >= slow_period:
        raise ValueError("fast_period must be smaller than slow_period")


def _build_features(
    candles: pd.DataFrame,
    *,
    fast_period: int,
    slow_period: int,
    atr_period: int,
) -> pd.DataFrame:
    """Indicator frame for BacktestEngine with configurable spans.

    ``calculate_indicators`` hard-codes EMA 9/21 and ATR 14; when the
    requested periods differ, those columns (and the derived
    price-vs-EMA21 / EMA-spread features) are recomputed with the
    same EWM formulas at the requested spans.
    """
    featured = calculate_indicators(candles)
    close = featured["close"]

    if fast_period != 9:
        featured["ema_9"] = close.ewm(span=fast_period, adjust=False).mean()
    if slow_period != 21:
        featured["ema_21"] = close.ewm(span=slow_period, adjust=False).mean()
        featured["price_vs_ema21"] = (
            (close - featured["ema_21"]) / featured["ema_21"] * 100
        )
        featured["ema_spread"] = featured["ema_9"] - featured["ema_21"]

    if atr_period != 14:
        featured["atr_14"] = featured["tr"].ewm(
            alpha=1 / atr_period,
            adjust=False,
            min_periods=atr_period,
        ).mean()

    return featured


def _zero_row(symbol: str, minimum_atr: float, avg_atr: float | None) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "minimum_atr": float(minimum_atr),
        "trades": 0,
        "win_rate": 0.0,
        "net_pnl": 0.0,
        "total_fees": 0.0,
        "gross_pnl": 0.0,
        "max_drawdown": 0.0,
        "avg_atr": avg_atr,
    }


def _summarize_result(
    result: BacktestResult, *, fee_pct: float, avg_atr: float | None
) -> dict[str, Any]:
    """Derive dollar fees/gross PnL by replaying BacktestEngine's formula.

    Each trade's ``pnl_pct`` already nets entry+exit fees
    (``2 * fee_pct`` percent), and ``pnl_amount`` compounds on the
    capital at entry, so replaying the trade list in order recovers
    the exact per-trade fee dollars the engine charged.
    """
    capital = result.initial_capital
    total_fees = 0.0
    gross_pnl = 0.0
    for trade in result.trades:
        fee_pct_total = 2.0 * fee_pct
        total_fees += capital * fee_pct_total / 100.0
        gross_pnl += capital * (trade.pnl_pct + fee_pct_total) / 100.0
        capital += trade.pnl_amount

    return {
        "symbol": result.symbol,
        "trades": int(result.total_trades),
        "win_rate": float(result.win_rate_pct) / 100.0,
        "net_pnl": float(result.final_capital - result.initial_capital),
        "total_fees": float(total_fees),
        "gross_pnl": float(gross_pnl),
        "max_drawdown": float(result.max_drawdown_pct),
        "avg_atr": avg_atr,
    }


def run_atr_sensitivity(
    db_path: str | Path = "data/atlas.db",
    symbols: str | list[str] | tuple[str, ...] | None = None,
    timeframe: str = "1m",
    minimum_atr_thresholds: list[float] | tuple[float, ...] | None = None,
    fast_period: int = 9,
    slow_period: int = 21,
    atr_period: int = 14,
    maximum_position_pct: float = 0.30,
    fee_rate: float = 0.001,
    initial_capital: float = 10_000.0,
) -> dict[str, Any]:
    """Sweep minimum-ATR thresholds (price units) per symbol, read-only.

    Returns a payload with run metadata and one result row per
    (symbol, threshold): ``trades``, ``win_rate`` (fraction),
    ``net_pnl``, ``total_fees``, ``gross_pnl``, ``max_drawdown``
    (percent), and ``avg_atr`` (mean warmed-up ATR in price units,
    identical across thresholds for a symbol). Symbols with too few
    candles for a warmed-up backtest yield zeroed rows.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    if not isinstance(timeframe, str) or not timeframe.strip():
        raise ValueError("timeframe must be a non-empty string")
    _validate_periods(fast_period, slow_period, atr_period)

    if (
        isinstance(maximum_position_pct, bool)
        or not isinstance(maximum_position_pct, (int, float))
        or not math.isfinite(float(maximum_position_pct))
        or not 0.0 < float(maximum_position_pct) <= 1.0
    ):
        raise ValueError("maximum_position_pct must be in (0, 1]")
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

    raw_thresholds = (
        list(DEFAULT_MINIMUM_ATR_THRESHOLDS)
        if minimum_atr_thresholds is None
        else list(minimum_atr_thresholds)
    )
    thresholds: list[float] = []
    for value in raw_thresholds:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) < 0.0
        ):
            raise ValueError("minimum_atr thresholds must be finite and >= 0")
        thresholds.append(float(value))
    if not thresholds:
        raise ValueError("at least one minimum_atr threshold is required")
    thresholds = sorted(set(thresholds))

    fee_pct = float(fee_rate) * 100.0
    results: list[dict[str, Any]] = []

    for symbol in symbol_list:
        candles = load_candles_readonly(path, symbol, timeframe)
        if candles.empty:
            for threshold in thresholds:
                results.append(_zero_row(symbol, threshold, None))
            continue

        featured = _build_features(
            candles,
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
            for threshold in thresholds:
                results.append(_zero_row(symbol, threshold, avg_atr))
            continue

        for threshold in thresholds:
            strategy = _MinimumAtrStrategy(
                AnalysisStrategyEngine(), threshold
            )
            engine = BacktestEngine(
                strategy,
                initial_capital=float(initial_capital),
                fee_pct=fee_pct,
            )
            result = engine.run(symbol=symbol, features=featured)
            row = _summarize_result(result, fee_pct=fee_pct, avg_atr=avg_atr)
            row["minimum_atr"] = float(threshold)
            results.append(row)

    return {
        "db_path": str(db_path),
        "timeframe": timeframe,
        "fast_period": int(fast_period),
        "slow_period": int(slow_period),
        "atr_period": int(atr_period),
        "maximum_position_pct": float(maximum_position_pct),
        "fee_rate": float(fee_rate),
        "initial_capital": float(initial_capital),
        "minimum_atr_unit": (
            "price units (mean true range), matching "
            "app.strategy.engine.StrategyEngine minimum_atr semantics"
        ),
        "results": results,
    }


def build_atr_sensitivity_table(
    db_path: str | Path = "data/atlas.db",
    symbols: str | list[str] | tuple[str, ...] | None = None,
    timeframe: str = "1m",
    minimum_atr_thresholds: list[float] | tuple[float, ...] | None = None,
    fast_period: int = 9,
    slow_period: int = 21,
    atr_period: int = 14,
    maximum_position_pct: float = 0.30,
    fee_rate: float = 0.001,
    initial_capital: float = 10_000.0,
) -> list[dict[str, Any]]:
    """Convenience wrapper returning only the comparison rows."""
    return run_atr_sensitivity(
        db_path=db_path,
        symbols=symbols,
        timeframe=timeframe,
        minimum_atr_thresholds=minimum_atr_thresholds,
        fast_period=fast_period,
        slow_period=slow_period,
        atr_period=atr_period,
        maximum_position_pct=maximum_position_pct,
        fee_rate=fee_rate,
        initial_capital=initial_capital,
    )["results"]


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    return "n/a"


def _fmt_atr(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.4f}"
    return "n/a"


def format_atr_sensitivity_markdown(payload: dict[str, Any]) -> str:
    """Format an ``run_atr_sensitivity`` payload as a comparison table."""
    lines = [
        "# ATLAS ATR Threshold Sensitivity",
        "",
        f"Database: `{payload.get('db_path', '')}` (read-only) | "
        f"Timeframe: `{payload.get('timeframe', '')}` | "
        f"Fast/slow: "
        f"{payload.get('fast_period')}/{payload.get('slow_period')} | "
        f"ATR period: {payload.get('atr_period')} | "
        f"Fee rate: {payload.get('fee_rate')}",
        "",
        f"minimum_atr unit: {payload.get('minimum_atr_unit', 'price units')}",
        "",
        "| Symbol | minimum_atr | Trades | Win rate | Net PnL | Total fees | Gross PnL | Max drawdown % | Avg ATR |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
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
            "| {symbol} | {threshold:.2f} | {trades} | {win_rate} | "
            "{net} | {fees} | {gross} | {drawdown} | {avg_atr} |".format(
                symbol=row.get("symbol", ""),
                threshold=float(row.get("minimum_atr") or 0.0),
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
            "> Read-only offline evaluation. maximum_position_pct="
            f"{payload.get('maximum_position_pct')} is recorded for live-config "
            "parity; BacktestEngine compounds full capital and has no "
            "position-size hook, so it does not alter these results. "
            "No orders are issued and the source database was not modified.",
            "",
        ]
    )
    return "\n".join(lines)


def _parse_symbols(raw: str) -> list[str]:
    symbols = [s.strip().upper() for s in raw.split(",") if s.strip()]
    if not symbols:
        raise ValueError("--symbols must specify at least one symbol")
    return symbols


def _parse_thresholds(raw: str) -> list[float]:
    values: list[float] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        values.append(float(part))
    if not values:
        raise ValueError("--thresholds must specify at least one value")
    return values


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.atr_sensitivity",
        description=(
            "Read-only ATR threshold sensitivity sweep over stored "
            "market_candles using the offline BacktestEngine."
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
        "--timeframe",
        default="1m",
        help="Candle timeframe to load (default: 1m).",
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
        "--thresholds",
        default=",".join(str(t) for t in DEFAULT_MINIMUM_ATR_THRESHOLDS),
        help=(
            "Comma-separated minimum_atr thresholds in price units "
            "(default: 0.0,5.0,10.0,20.0)."
        ),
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
    payload = run_atr_sensitivity(
        db_path=args.db,
        symbols=_parse_symbols(args.symbols),
        timeframe=args.timeframe,
        minimum_atr_thresholds=_parse_thresholds(args.thresholds),
        fast_period=args.fast,
        slow_period=args.slow,
        atr_period=args.atr_period,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_atr_sensitivity_markdown(payload), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
