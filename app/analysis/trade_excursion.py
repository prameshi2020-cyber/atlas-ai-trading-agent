"""Standalone, strictly read-only trade excursion (MFE/MAE) analyzer.

Reads ``CLOSED`` rows from ``trade_journal`` and matching ``1m``
candles from ``market_candles`` through a SQLite read-only URI
connection (``file:...?mode=ro``, ``uri=True``) — the convention
shared by :mod:`app.analysis.symbol_breakdown` and
:mod:`app.analysis.intent_audit` — so the source database is never
modified. For each covered trade the maximum favorable excursion
(MFE) and maximum adverse excursion (MAE) are computed from candle
highs/lows over ``[entry_time, exit_time]`` in percent of entry
price; trades without covering candles (or with a non-positive
entry price, unparseable timestamps, or an unrecognized side) are
counted as uncovered instead of crashing the analysis.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

__all__ = ["build_trade_excursion_from_db", "format_trade_excursion_markdown", "main"]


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


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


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


def _read_candles_by_symbol(db_path: Path) -> dict[str, list[tuple[datetime, float, float]]]:
    """Load (timestamp, high, low) for all 1m candles, grouped by symbol."""
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "market_candles" not in tables:
            return {}
        rows = conn.execute(
            """
            SELECT symbol, timestamp, high, low
            FROM market_candles
            WHERE timeframe = '1m'
            ORDER BY timestamp ASC
            """
        ).fetchall()
    finally:
        conn.close()

    by_symbol: dict[str, list[tuple[datetime, float, float]]] = {}
    for row in rows:
        record = dict(row)
        symbol = str(record.get("symbol") or "").strip().upper() or "unknown"
        ts = _parse_timestamp(record.get("timestamp"))
        high = _to_float(record.get("high"))
        low = _to_float(record.get("low"))
        if ts is None or high is None or low is None:
            continue
        by_symbol.setdefault(symbol, []).append((ts, high, low))
    for candles in by_symbol.values():
        candles.sort(key=lambda item: item[0])
    return by_symbol


def _new_bucket() -> dict[str, Any]:
    return {
        "closed_trades": 0,
        "covered_trades": 0,
        "_mfe_sum": 0.0,
        "_mae_sum": 0.0,
        "_winners": 0,
        "_winners_mfe_sum": 0.0,
        "_losers": 0,
        "_losers_mfe_sum": 0.0,
        "_losers_reached": 0,
    }


def _finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    covered = int(bucket["covered_trades"])
    losers = int(bucket["_losers"])
    return {
        "closed_trades": int(bucket["closed_trades"]),
        "covered_trades": covered,
        "uncovered_trades": int(bucket["closed_trades"]) - covered,
        "avg_mfe_pct": (bucket["_mfe_sum"] / covered) if covered else None,
        "avg_mae_pct": (bucket["_mae_sum"] / covered) if covered else None,
        "winners_avg_mfe_pct": (
            bucket["_winners_mfe_sum"] / bucket["_winners"]
            if bucket["_winners"]
            else None
        ),
        "losers_avg_mfe_pct": (
            bucket["_losers_mfe_sum"] / losers if losers else None
        ),
        "losers_reached_breakeven_count": int(bucket["_losers_reached"]),
        "losers_reached_breakeven_pct": (
            bucket["_losers_reached"] / losers * 100.0 if losers else None
        ),
    }


def _trade_excursion(
    record: dict[str, Any],
    candles: list[tuple[datetime, float, float]],
) -> tuple[float, float] | None:
    """Return (mfe_pct, mae_pct) or None when the trade is uncovered."""
    side = str(record.get("side") or "").strip().upper()
    if side not in ("LONG", "SHORT"):
        return None
    entry_price = _to_float(record.get("entry_price"))
    if entry_price is None or entry_price <= 0.0:
        return None
    entry_dt = _parse_timestamp(record.get("entry_time"))
    exit_dt = _parse_timestamp(record.get("exit_time"))
    if entry_dt is None or exit_dt is None or exit_dt < entry_dt:
        return None

    highs = [high for ts, high, _low in candles if entry_dt <= ts <= exit_dt]
    lows = [low for ts, _high, low in candles if entry_dt <= ts <= exit_dt]
    if not highs or not lows:
        return None

    max_high = max(highs)
    min_low = min(lows)
    if side == "LONG":
        mfe_pct = max(0.0, (max_high - entry_price) / entry_price * 100.0)
        mae_pct = max(0.0, (entry_price - min_low) / entry_price * 100.0)
    else:  # SHORT
        mfe_pct = max(0.0, (entry_price - min_low) / entry_price * 100.0)
        mae_pct = max(0.0, (max_high - entry_price) / entry_price * 100.0)
    return float(mfe_pct), float(mae_pct)


def build_trade_excursion_from_db(
    db_path: str | Path = "data/atlas.db",
    since_exit_time: str | None = None,
    round_trip_cost_pct: float = 0.30,
) -> dict[str, Any]:
    """Build per-trade MFE/MAE excursions for closed journal trades.

    ``since_exit_time`` (ISO-8601) keeps only trades whose parsed
    ``exit_time`` is at or after that instant. Winners are covered
    trades with ``pnl > 0``; losers are covered trades with
    ``pnl <= 0``. ``losers_reached_breakeven_pct`` is the share of
    covered losers whose MFE reached ``round_trip_cost_pct``.
    Missing/empty tables yield zeroed summaries; a missing database
    file raises ``FileNotFoundError``.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    since = _parse_since(since_exit_time)
    if (
        isinstance(round_trip_cost_pct, bool)
        or not isinstance(round_trip_cost_pct, (int, float))
        or not math.isfinite(float(round_trip_cost_pct))
        or float(round_trip_cost_pct) < 0.0
    ):
        raise ValueError("round_trip_cost_pct must be a finite number >= 0")
    cost_pct = float(round_trip_cost_pct)

    trades = _read_closed_trades(path)
    candles_by_symbol = _read_candles_by_symbol(path)

    overall = _new_bucket()
    by_symbol: dict[str, dict[str, Any]] = {}

    for record in trades:
        if since is not None:
            exit_dt = _parse_timestamp(record.get("exit_time"))
            if exit_dt is None or exit_dt < since:
                continue

        symbol = str(record.get("symbol") or "").strip().upper() or "unknown"
        bucket = by_symbol.setdefault(symbol, _new_bucket())
        bucket["closed_trades"] += 1
        overall["closed_trades"] += 1

        excursion = _trade_excursion(
            record, candles_by_symbol.get(symbol, [])
        )
        if excursion is None:
            continue
        mfe_pct, mae_pct = excursion
        pnl = _to_float(record.get("pnl")) or 0.0

        for target in (bucket, overall):
            target["covered_trades"] += 1
            target["_mfe_sum"] += mfe_pct
            target["_mae_sum"] += mae_pct
            if pnl > 0.0:
                target["_winners"] += 1
                target["_winners_mfe_sum"] += mfe_pct
            else:
                target["_losers"] += 1
                target["_losers_mfe_sum"] += mfe_pct
                if mfe_pct >= cost_pct:
                    target["_losers_reached"] += 1

    return {
        "db_path": str(db_path),
        "since_exit_time": since_exit_time,
        "round_trip_cost_pct": cost_pct,
        "overall": _finalize_bucket(overall),
        "by_symbol": {
            symbol: _finalize_bucket(by_symbol[symbol])
            for symbol in sorted(by_symbol)
        },
    }


def _fmt_pct_or_na(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.4f}%"
    return "n/a"


def _summary_row(label: str, summary: dict[str, Any]) -> str:
    return (
        "| {label} | {closed} | {covered} | {uncovered} | {mfe} | {mae} | "
        "{win_mfe} | {lose_mfe} | {reached} | {reached_pct} |".format(
            label=label,
            closed=summary.get("closed_trades", 0),
            covered=summary.get("covered_trades", 0),
            uncovered=summary.get("uncovered_trades", 0),
            mfe=_fmt_pct_or_na(summary.get("avg_mfe_pct")),
            mae=_fmt_pct_or_na(summary.get("avg_mae_pct")),
            win_mfe=_fmt_pct_or_na(summary.get("winners_avg_mfe_pct")),
            lose_mfe=_fmt_pct_or_na(summary.get("losers_avg_mfe_pct")),
            reached=summary.get("losers_reached_breakeven_count", 0),
            reached_pct=_fmt_pct_or_na(
                summary.get("losers_reached_breakeven_pct")
            ),
        )
    )


def format_trade_excursion_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
) -> str:
    """Format a trade-excursion payload as Markdown summary tables."""
    lines = [
        "# ATLAS Trade Excursion (MFE/MAE)",
        "",
        f"Database: `{db_path}` (read-only)"
        + (
            f" | since_exit_time: `{payload.get('since_exit_time')}`"
            if payload.get("since_exit_time")
            else ""
        )
        + f" | Round-trip cost: {_fmt_pct_or_na(payload.get('round_trip_cost_pct'))}",
        "",
        "> Read-only excursion analysis. No orders are issued and the "
        "source database was not modified.",
        "",
        "## Excursion Summary",
        "",
        "| Symbol | Closed | Covered | Uncovered | Avg MFE % | Avg MAE % | Winners avg MFE % | Losers avg MFE % | Losers reached BE | Losers reached BE % |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        _summary_row("overall", payload.get("overall") or {}),
    ]
    for symbol in sorted(payload.get("by_symbol") or {}):
        lines.append(
            _summary_row(symbol, payload["by_symbol"][symbol])
        )
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.trade_excursion",
        description=(
            "Read-only MFE/MAE trade excursion analysis from "
            "trade_journal and 1m market_candles."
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
        "--cost-pct",
        type=float,
        default=0.30,
        help="Round-trip cost percent for breakeven classification (default: 0.30).",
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
    payload = build_trade_excursion_from_db(
        db_path=args.db,
        since_exit_time=args.since,
        round_trip_cost_pct=args.cost_pct,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_trade_excursion_markdown(payload, db_path=args.db), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
