"""Standalone, strictly read-only friction breakeven & volatility-to-cost
analyzer for ATLAS.

Connects to SQLite strictly in read-only URI mode
(``file:...?mode=ro``, ``uri=True``) — the convention shared by
:mod:`app.analysis.symbol_breakdown`,
:mod:`app.analysis.atr_sensitivity`, and
:mod:`app.analysis.timeframe_sensitivity`, whose candle loader,
resampler, and ATR feature builder are reused here — so the source
database is never modified.

It answers one operator question from two sides:

* **Realized friction** — what closed ``trade_journal`` trades
  actually paid: per-symbol and overall ``avg_fee_pct`` against
  ``avg_net_pnl_pct`` / ``avg_gross_pnl_pct`` (gross = net + fees,
  matching :mod:`app.analysis.operator_summary`).
* **Configured breakeven vs volatility** — the round-trip cost
  percentage implied by ``fee_rate``/``slippage_bps`` versus the
  average ATR-as-percent-of-price on resampled ``market_candles``.
  ``atr_to_breakeven_ratio >= 1.0`` means a single average ATR move
  exceeds round-trip friction.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.analysis.atr_sensitivity import DEFAULT_SYMBOLS, _build_features, load_candles_readonly
from app.analysis.timeframe_sensitivity import _parse_timeframe, resample_candles

__all__ = [
    "build_friction_breakeven_from_db",
    "format_friction_breakeven_markdown",
    "main",
]

_SOURCE_TIMEFRAME = "1m"


def _read_only_uri(db_path: Path) -> str:
    """Build a SQLite ``mode=ro`` URI with percent-encoded specials."""
    abs_path = db_path.resolve()
    posix_path = abs_path.as_posix()
    if posix_path.startswith("//?/"):
        posix_path = posix_path[4:]
    quoted = quote(posix_path, safe="/:")
    return f"file:{quoted}?mode=ro"


def _validate_non_negative_finite(name: str, value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < 0.0
    ):
        raise ValueError(f"{name} must be a finite number >= 0")
    return float(value)


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _configured_breakeven_pct(fee_rate: float, slippage_bps: float) -> float:
    """Round-trip cost percent: entry+exit fees and slippage each side."""
    return (2.0 * fee_rate + 2.0 * (slippage_bps / 10000.0)) * 100.0


def _finalize_friction_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    valid = int(bucket["_valid"])
    return {
        "trades": int(bucket["trades"]),
        "avg_notional": (bucket["_notional_sum"] / valid) if valid else None,
        "avg_fee_pct": (bucket["_fee_pct_sum"] / valid) if valid else None,
        "avg_net_pnl_pct": (bucket["_net_pct_sum"] / valid) if valid else None,
        "avg_gross_pnl_pct": (bucket["_gross_pct_sum"] / valid) if valid else None,
    }


def _new_bucket() -> dict[str, Any]:
    return {
        "trades": 0,
        "_valid": 0,
        "_notional_sum": 0.0,
        "_fee_pct_sum": 0.0,
        "_net_pct_sum": 0.0,
        "_gross_pct_sum": 0.0,
    }


def _read_closed_journal(db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "trade_journal" not in tables:
            return []
        rows = conn.execute(
            "SELECT * FROM trade_journal WHERE status = 'CLOSED'"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _realized_journal_friction(
    db_path: Path, requested_symbols: list[str] | None
) -> dict[str, Any]:
    rows = _read_closed_journal(db_path)

    overall = _new_bucket()
    by_symbol_buckets: dict[str, dict[str, Any]] = {}
    if requested_symbols is not None:
        for symbol in requested_symbols:
            by_symbol_buckets[symbol] = _new_bucket()

    for record in rows:
        symbol = str(record.get("symbol") or "").strip().upper() or "unknown"
        if requested_symbols is not None and symbol not in by_symbol_buckets:
            continue

        bucket = by_symbol_buckets.setdefault(symbol, _new_bucket())
        bucket["trades"] += 1
        overall["trades"] += 1

        quantity = _to_float(record.get("quantity"))
        entry_price = _to_float(record.get("entry_price"))
        fee = _to_float(record.get("fee")) or 0.0
        pnl = _to_float(record.get("pnl")) or 0.0
        if quantity is None or entry_price is None:
            continue
        notional = abs(quantity * entry_price)
        if notional <= 0.0:
            continue

        fee_pct = fee / notional * 100.0
        net_pct = pnl / notional * 100.0
        gross_pct = (pnl + fee) / notional * 100.0
        for target in (bucket, overall):
            target["_valid"] += 1
            target["_notional_sum"] += notional
            target["_fee_pct_sum"] += fee_pct
            target["_net_pct_sum"] += net_pct
            target["_gross_pct_sum"] += gross_pct

    return {
        "overall": _finalize_friction_bucket(overall),
        "by_symbol": {
            symbol: _finalize_friction_bucket(by_symbol_buckets[symbol])
            for symbol in sorted(by_symbol_buckets)
        },
    }


def _volatility_for_symbol_timeframe(
    candles_1m, timeframe_label: str, *, atr_period: int, breakeven_pct: float
) -> dict[str, Any]:
    resampled = resample_candles(candles_1m, timeframe_label)
    bars = len(resampled)
    empty = {
        "bars": int(bars),
        "avg_close": None,
        "avg_atr": None,
        "avg_atr_pct": None,
        "atr_to_breakeven_ratio": None,
    }
    if bars == 0:
        return empty

    featured = _build_features(
        resampled, fast_period=9, slow_period=21, atr_period=atr_period
    )
    valid = featured.dropna(subset=["atr_14"])
    if valid.empty:
        closes = resampled["close"].dropna()
        empty["avg_close"] = float(closes.mean()) if not closes.empty else None
        return empty

    avg_close = float(valid["close"].mean())
    avg_atr = float(valid["atr_14"].mean())
    avg_atr_pct = float((valid["atr_14"] / valid["close"]).mean() * 100.0)
    ratio = (avg_atr_pct / breakeven_pct) if breakeven_pct > 0.0 else None
    return {
        "bars": int(bars),
        "avg_close": avg_close,
        "avg_atr": avg_atr,
        "avg_atr_pct": avg_atr_pct,
        "atr_to_breakeven_ratio": ratio,
    }


def build_friction_breakeven_from_db(
    db_path: str | Path = "data/atlas.db",
    symbols: list[str] | tuple[str, ...] | None = None,
    timeframes: list[str] | tuple[str, ...] = ("1m", "5m", "15m"),
    atr_period: int = 14,
    fee_rate: float = 0.001,
    slippage_bps: float = 5.0,
) -> dict[str, Any]:
    """Build the friction-breakeven / volatility-to-cost analysis.

    ``symbols=None`` analyzes every symbol present in the closed
    journal and the default candle symbols (BTCUSDT, ETHUSDT,
    SOLUSDT) for volatility; an explicit list restricts both sides
    (journal buckets for requested symbols are always present, even
    with zero trades). Missing/empty tables yield zeroed buckets
    and ``None`` averages rather than errors; a missing database
    file raises ``FileNotFoundError``.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    if isinstance(atr_period, bool) or not isinstance(atr_period, int) or atr_period <= 0:
        raise ValueError("atr_period must be a positive integer")
    fee_rate_value = _validate_non_negative_finite("fee_rate", fee_rate)
    slippage_value = _validate_non_negative_finite("slippage_bps", slippage_bps)
    breakeven_pct = _configured_breakeven_pct(fee_rate_value, slippage_value)

    requested_symbols: list[str] | None = None
    if symbols is not None:
        requested_symbols = [
            str(s).strip().upper() for s in symbols if str(s).strip()
        ]
        if not requested_symbols:
            raise ValueError("at least one symbol is required when symbols is given")
    candle_symbols = requested_symbols or list(DEFAULT_SYMBOLS)

    parsed_timeframes: dict[str, str] = {}
    for label in list(timeframes):
        _freq, _minutes, canonical = _parse_timeframe(str(label))
        parsed_timeframes[canonical] = canonical
    if not parsed_timeframes:
        raise ValueError("at least one timeframe is required")
    ordered_timeframes = list(parsed_timeframes)

    realized = _realized_journal_friction(path, requested_symbols)

    volatility: dict[str, dict[str, Any]] = {}
    for symbol in candle_symbols:
        candles_1m = load_candles_readonly(path, symbol, _SOURCE_TIMEFRAME)
        volatility[symbol] = {
            canonical: _volatility_for_symbol_timeframe(
                candles_1m,
                canonical,
                atr_period=atr_period,
                breakeven_pct=breakeven_pct,
            )
            for canonical in ordered_timeframes
        }

    return {
        "db_path": str(db_path),
        "fee_rate": fee_rate_value,
        "slippage_bps": slippage_value,
        "atr_period": int(atr_period),
        "configured_round_trip_breakeven_pct": breakeven_pct,
        "realized_journal_friction": realized,
        "volatility_vs_friction": volatility,
    }


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    return "n/a"


def _fmt_pct(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.4f}%"
    return "n/a"


def _fmt_ratio(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.4f}"
    return "n/a"


def _exceeds(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "yes" if float(value) >= 1.0 else "no"
    return "n/a"


def format_friction_breakeven_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
) -> str:
    """Format a friction-breakeven payload as Markdown summary tables."""
    breakeven = payload.get("configured_round_trip_breakeven_pct")
    realized = payload.get("realized_journal_friction") or {}
    overall = realized.get("overall") or {}
    by_symbol = realized.get("by_symbol") or {}
    volatility = payload.get("volatility_vs_friction") or {}

    lines = [
        "# ATLAS Friction Breakeven & Volatility-to-Cost",
        "",
        f"Database: `{db_path}` (read-only) | "
        f"Fee rate: {payload.get('fee_rate')} | "
        f"Slippage (bps/side): {payload.get('slippage_bps')} | "
        f"ATR period: {payload.get('atr_period')}",
        "",
        f"Configured round-trip breakeven: **{_fmt_pct(breakeven)}**",
        "",
        "> Read-only analysis. No orders are issued and the source "
        "database was not modified.",
        "",
        "## Realized Journal Friction",
        "",
        "| Symbol | Trades | Avg notional | Avg fee % | Avg net PnL % | Avg gross PnL % |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
        "| overall | {trades} | {notional} | {fee} | {net} | {gross} |".format(
            trades=overall.get("trades", 0),
            notional=_fmt_money(overall.get("avg_notional")),
            fee=_fmt_pct(overall.get("avg_fee_pct")),
            net=_fmt_pct(overall.get("avg_net_pnl_pct")),
            gross=_fmt_pct(overall.get("avg_gross_pnl_pct")),
        ),
    ]
    for symbol in sorted(by_symbol):
        bucket = by_symbol[symbol]
        lines.append(
            "| {symbol} | {trades} | {notional} | {fee} | {net} | {gross} |".format(
                symbol=symbol,
                trades=bucket.get("trades", 0),
                notional=_fmt_money(bucket.get("avg_notional")),
                fee=_fmt_pct(bucket.get("avg_fee_pct")),
                net=_fmt_pct(bucket.get("avg_net_pnl_pct")),
                gross=_fmt_pct(bucket.get("avg_gross_pnl_pct")),
            )
        )

    lines.extend(
        [
            "",
            "## Volatility vs Friction",
            "",
            "| Symbol | Timeframe | Bars | Avg close | Avg ATR | Avg ATR % | ATR/breakeven | ATR move exceeds friction? |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for symbol in sorted(volatility):
        for timeframe in volatility[symbol]:
            entry = volatility[symbol][timeframe]
            lines.append(
                "| {symbol} | {tf} | {bars} | {close} | {atr} | {atr_pct} | "
                "{ratio} | {exceeds} |".format(
                    symbol=symbol,
                    tf=timeframe,
                    bars=entry.get("bars", 0),
                    close=_fmt_money(entry.get("avg_close")),
                    atr=_fmt_money(entry.get("avg_atr")),
                    atr_pct=_fmt_pct(entry.get("avg_atr_pct")),
                    ratio=_fmt_ratio(entry.get("atr_to_breakeven_ratio")),
                    exceeds=_exceeds(entry.get("atr_to_breakeven_ratio")),
                )
            )
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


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
        prog="python -m app.analysis.friction_breakeven",
        description=(
            "Read-only friction breakeven and volatility-to-cost "
            "analysis from trade_journal and market_candles."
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
        default="1m,5m,15m",
        help="Comma-separated target timeframes (default: 1m,5m,15m).",
    )
    parser.add_argument(
        "--atr-period",
        type=int,
        default=14,
        help="ATR period (default: 14).",
    )
    parser.add_argument(
        "--fee-rate",
        type=float,
        default=0.001,
        help="Per-side fee fraction (default: 0.001).",
    )
    parser.add_argument(
        "--slippage-bps",
        type=float,
        default=5.0,
        help="Per-side slippage in basis points (default: 5.0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print deterministic JSON instead of Markdown tables.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns a process exit code."""
    args = _build_parser().parse_args(argv)
    payload = build_friction_breakeven_from_db(
        db_path=args.db,
        symbols=_parse_symbols(args.symbols),
        timeframes=tuple(_parse_timeframes(args.timeframes)),
        atr_period=args.atr_period,
        fee_rate=args.fee_rate,
        slippage_bps=args.slippage_bps,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_friction_breakeven_markdown(payload, db_path=args.db), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
