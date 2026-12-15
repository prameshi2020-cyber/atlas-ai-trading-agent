"""Standalone, strictly read-only session & volatility-regime analyzer.

Reads ``CLOSED`` rows from ``trade_journal`` and ``1m``
``market_candles`` through a SQLite read-only URI connection
(``file:...?mode=ro``, ``uri=True``) — the conventions shared by
:mod:`app.analysis.symbol_breakdown`,
:mod:`app.analysis.atr_sensitivity`, and
:mod:`app.analysis.trade_excursion`, whose candle loader and ATR
feature builder are reused here — so the source database is never
modified.

Trades are bucketed two ways:

* **Session** — by parsed UTC ``entry_time`` hour
  (``asia_00_08``, ``europe_08_16``, ``us_16_24``, ``unknown``).
* **Volatility regime** — each trade is matched to the latest
  warmed-up ``atr_14 / close * 100`` at or before its entry time
  for its symbol, and covered trades are classified into tertiles
  (``low_vol`` / ``mid_vol`` / ``high_vol``) by ATR% quantile;
  trades without a matched ATR are ``unclassified``.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.analysis.atr_sensitivity import _build_features, load_candles_readonly

__all__ = ["build_regime_audit_from_db", "format_regime_audit_markdown", "main"]

SESSIONS: tuple[str, ...] = ("asia_00_08", "europe_08_16", "us_16_24", "unknown")
REGIMES: tuple[str, ...] = ("low_vol", "mid_vol", "high_vol", "unclassified")


def _read_only_uri(db_path: Path) -> str:
    """Build a SQLite ``mode=ro`` URI with percent-encoded specials."""
    abs_path = db_path.resolve()
    posix_path = abs_path.as_posix()
    if posix_path.startswith("//?/"):
        posix_path = posix_path[4:]
    quoted = quote(posix_path, safe="/:")
    return f"file:{quoted}?mode=ro"


def _parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp; naive values are assumed UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_since(since_exit_time: str | None) -> datetime | None:
    if since_exit_time is None:
        return None
    if not isinstance(since_exit_time, str) or not since_exit_time.strip():
        raise ValueError(
            "since_exit_time must be a non-empty ISO-8601 string or None"
        )
    parsed = _parse_timestamp(since_exit_time)
    if parsed is None:
        raise ValueError(
            f"since_exit_time is not a valid ISO-8601 timestamp: "
            f"{since_exit_time!r}"
        )
    return parsed


def _to_float(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _read_closed_trades(db_path: Path) -> list[dict[str, Any]]:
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


def _session_for(entry_dt: datetime | None) -> str:
    if entry_dt is None:
        return "unknown"
    hour = entry_dt.astimezone(timezone.utc).hour
    if hour < 8:
        return "asia_00_08"
    if hour < 16:
        return "europe_08_16"
    return "us_16_24"


def _new_bucket() -> dict[str, Any]:
    return {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "_net_pnl": 0.0,
        "_total_fees": 0.0,
        "_atr_pct_sum": 0.0,
        "_atr_pct_count": 0,
    }


def _add_trade(bucket: dict[str, Any], pnl: float, fee: float, atr_pct: float | None) -> None:
    bucket["trades"] += 1
    if pnl > 0.0:
        bucket["wins"] += 1
    else:
        bucket["losses"] += 1
    bucket["_net_pnl"] += pnl
    bucket["_total_fees"] += fee
    if atr_pct is not None:
        bucket["_atr_pct_sum"] += atr_pct
        bucket["_atr_pct_count"] += 1


def _finalize_bucket(bucket: dict[str, Any], *, with_atr: bool) -> dict[str, Any]:
    trades = int(bucket["trades"])
    net_pnl = float(bucket["_net_pnl"])
    total_fees = float(bucket["_total_fees"])
    finalized: dict[str, Any] = {
        "trades": trades,
        "wins": int(bucket["wins"]),
        "losses": int(bucket["losses"]),
        "win_rate": (float(bucket["wins"]) / trades) if trades else 0.0,
        "net_pnl": net_pnl,
        "total_fees": total_fees,
        "gross_pnl": net_pnl + total_fees,
        "avg_pnl": (net_pnl / trades) if trades else 0.0,
    }
    if with_atr:
        count = int(bucket["_atr_pct_count"])
        finalized["avg_entry_atr_pct"] = (
            bucket["_atr_pct_sum"] / count if count else None
        )
    return finalized


def _quantile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolation quantile (type-7) of pre-sorted values."""
    n = len(sorted_values)
    if n == 1:
        return float(sorted_values[0])
    position = (n - 1) * q
    lower = int(math.floor(position))
    upper = min(lower + 1, n - 1)
    fraction = position - lower
    return float(
        sorted_values[lower]
        + fraction * (sorted_values[upper] - sorted_values[lower])
    )


def _atr_series_by_symbol(
    db_path: Path, symbols: list[str], atr_period: int
) -> dict[str, tuple[list[datetime], list[float]]]:
    """Warmed-up (timestamps, atr_pct) series per symbol from 1m candles."""
    series: dict[str, tuple[list[datetime], list[float]]] = {}
    for symbol in symbols:
        candles = load_candles_readonly(db_path, symbol, "1m")
        timestamps: list[datetime] = []
        atr_pcts: list[float] = []
        if not candles.empty:
            featured = _build_features(
                candles, fast_period=9, slow_period=21, atr_period=atr_period
            )
            valid = featured.dropna(subset=["atr_14"])
            for ts, atr, close in zip(
                valid["timestamp"], valid["atr_14"], valid["close"]
            ):
                atr_f = float(atr)
                close_f = float(close)
                if not math.isfinite(atr_f) or not math.isfinite(close_f) or close_f == 0.0:
                    continue
                timestamps.append(ts)
                atr_pcts.append(atr_f / close_f * 100.0)
        series[symbol] = (timestamps, atr_pcts)
    return series


def build_regime_audit_from_db(
    db_path: str | Path = "data/atlas.db",
    since_exit_time: str | None = None,
    atr_period: int = 14,
) -> dict[str, Any]:
    """Build session and volatility-regime performance buckets.

    ``since_exit_time`` (ISO-8601) keeps only closed trades whose
    parsed ``exit_time`` is at or after that instant. All four
    session buckets and all four regime buckets are always present
    (zeroed when empty). Volatility tertiles are the 33⅓/66⅔
    linear-interpolation quantiles of matched trades' entry ATR%;
    both are ``None`` when no trade could be matched. A missing
    database file raises ``FileNotFoundError``; missing tables
    yield zeroed buckets.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    since = _parse_since(since_exit_time)
    if isinstance(atr_period, bool) or not isinstance(atr_period, int) or atr_period <= 0:
        raise ValueError("atr_period must be a positive integer")

    trades = _read_closed_trades(path)

    selected: list[tuple[dict[str, Any], datetime | None, float, float]] = []
    symbols_needed: list[str] = []
    seen_symbols: set[str] = set()
    for record in trades:
        if since is not None:
            exit_dt = _parse_timestamp(record.get("exit_time"))
            if exit_dt is None or exit_dt < since:
                continue
        symbol = str(record.get("symbol") or "").strip().upper() or "unknown"
        if symbol not in seen_symbols:
            seen_symbols.add(symbol)
            symbols_needed.append(symbol)
        selected.append(
            (
                record,
                _parse_timestamp(record.get("entry_time")),
                _to_float(record.get("pnl")),
                _to_float(record.get("fee")),
            )
        )

    atr_series = _atr_series_by_symbol(path, symbols_needed, atr_period)

    # First pass: match ATR% per trade and collect covered values.
    matched: list[tuple[dict[str, Any], datetime | None, float, float, float | None]] = []
    covered_values: list[float] = []
    for record, entry_dt, pnl, fee in selected:
        symbol = str(record.get("symbol") or "").strip().upper() or "unknown"
        atr_pct: float | None = None
        if entry_dt is not None:
            timestamps, atr_pcts = atr_series.get(symbol, ([], []))
            index = bisect.bisect_right(timestamps, entry_dt) - 1
            if index >= 0:
                atr_pct = float(atr_pcts[index])
        if atr_pct is not None:
            covered_values.append(atr_pct)
        matched.append((record, entry_dt, pnl, fee, atr_pct))

    if covered_values:
        sorted_values = sorted(covered_values)
        tertile_1 = _quantile(sorted_values, 1.0 / 3.0)
        tertile_2 = _quantile(sorted_values, 2.0 / 3.0)
    else:
        tertile_1 = None
        tertile_2 = None

    session_buckets = {name: _new_bucket() for name in SESSIONS}
    regime_buckets = {name: _new_bucket() for name in REGIMES}

    for _record, entry_dt, pnl, fee, atr_pct in matched:
        _add_trade(session_buckets[_session_for(entry_dt)], pnl, fee, None)

        if atr_pct is None or tertile_1 is None or tertile_2 is None:
            regime = "unclassified"
        elif atr_pct <= tertile_1:
            regime = "low_vol"
        elif atr_pct <= tertile_2:
            regime = "mid_vol"
        else:
            regime = "high_vol"
        _add_trade(regime_buckets[regime], pnl, fee, atr_pct)

    return {
        "db_path": str(db_path),
        "since_exit_time": since_exit_time,
        "atr_period": int(atr_period),
        "atr_pct_tertiles": {
            "tertile_1": tertile_1,
            "tertile_2": tertile_2,
        },
        "by_session": {
            name: _finalize_bucket(session_buckets[name], with_atr=False)
            for name in SESSIONS
        },
        "by_volatility_regime": {
            name: _finalize_bucket(regime_buckets[name], with_atr=True)
            for name in REGIMES
        },
    }


def _fmt_pct_or_na(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.4f}%"
    return "n/a"


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    return "n/a"


def _bucket_row(label: str, bucket: dict[str, Any], *, with_atr: bool) -> str:
    row = (
        "| {label} | {trades} | {wins} | {losses} | {win_rate:.4f} | "
        "{net} | {fees} | {gross} | {avg} |".format(
            label=label,
            trades=bucket.get("trades", 0),
            wins=bucket.get("wins", 0),
            losses=bucket.get("losses", 0),
            win_rate=float(bucket.get("win_rate") or 0.0),
            net=_fmt_money(bucket.get("net_pnl")),
            fees=_fmt_money(bucket.get("total_fees")),
            gross=_fmt_money(bucket.get("gross_pnl")),
            avg=_fmt_money(bucket.get("avg_pnl")),
        )
    )
    if with_atr:
        row += f" {_fmt_pct_or_na(bucket.get('avg_entry_atr_pct'))} |"
    return row


def format_regime_audit_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
) -> str:
    """Format a regime-audit payload as Markdown summary tables."""
    tertiles = payload.get("atr_pct_tertiles") or {}
    lines = [
        "# ATLAS Session & Volatility Regime Audit",
        "",
        f"Database: `{db_path}` (read-only)"
        + (
            f" | since_exit_time: `{payload.get('since_exit_time')}`"
            if payload.get("since_exit_time")
            else ""
        )
        + f" | ATR period: {payload.get('atr_period')} | "
        f"ATR% tertiles: low<= {_fmt_pct_or_na(tertiles.get('tertile_1'))}, "
        f"mid<= {_fmt_pct_or_na(tertiles.get('tertile_2'))}",
        "",
        "> Read-only analysis. No orders are issued and the source "
        "database was not modified.",
        "",
        "## By Session (UTC entry hour)",
        "",
        "| Session | Trades | Wins | Losses | Win rate | Net PnL | Fees | Gross PnL | Avg PnL |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in SESSIONS:
        lines.append(
            _bucket_row(name, (payload.get("by_session") or {}).get(name, {}), with_atr=False)
        )

    lines.extend(
        [
            "",
            "## By Volatility Regime (entry ATR%)",
            "",
            "| Regime | Trades | Wins | Losses | Win rate | Net PnL | Fees | Gross PnL | Avg PnL | Avg entry ATR % |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for name in REGIMES:
        lines.append(
            _bucket_row(
                name,
                (payload.get("by_volatility_regime") or {}).get(name, {}),
                with_atr=True,
            )
        )
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.regime_audit",
        description=(
            "Read-only session and volatility-regime performance "
            "analysis from trade_journal and 1m market_candles."
        ),
    )
    parser.add_argument(
        "--db",
        default="data/atlas.db",
        help="Path to the ATLAS SQLite database (read-only; default: data/atlas.db).",
    )
    parser.add_argument(
        "--since",
        default=None,
        help=(
            "Optional ISO-8601 exit_time filter, e.g. "
            "2026-12-15T16:50:00+00:00."
        ),
    )
    parser.add_argument(
        "--atr-period",
        type=int,
        default=14,
        help="ATR period for volatility matching (default: 14).",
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
    payload = build_regime_audit_from_db(
        db_path=args.db,
        since_exit_time=args.since,
        atr_period=args.atr_period,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_regime_audit_markdown(payload, db_path=args.db), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
