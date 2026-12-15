"""Standalone, strictly read-only fill slippage & execution quality
auditor for ATLAS.

Reads ``CLOSED`` rows from ``trade_journal`` and ``1m`` rows from
``market_candles`` through a SQLite read-only URI connection
(``file:...?mode=ro``, ``uri=True``) — the convention shared by
:mod:`app.analysis.trade_excursion` and
:mod:`app.analysis.symbol_breakdown` — so the source database is
never modified. It reports realized fee-rate consistency in basis
points, adverse fill slippage versus the matching candle close at
entry/exit, and per-exit-reason quality aggregates. Trades without
matching candles simply do not contribute to slippage averages.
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

__all__ = [
    "build_execution_quality_from_db",
    "format_execution_quality_markdown",
    "main",
]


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


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _read_closed_trades(db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if "trade_journal" not in _table_names(conn):
            return []
        rows = conn.execute(
            "SELECT * FROM trade_journal WHERE status = 'CLOSED'"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _read_candle_closes(db_path: Path) -> dict[str, dict[datetime, float]]:
    """Map symbol -> {timestamp: close} for 1m candles."""
    conn = sqlite3.connect(_read_only_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if "market_candles" not in _table_names(conn):
            return {}
        rows = conn.execute(
            """
            SELECT symbol, timestamp, close
            FROM market_candles
            WHERE timeframe = '1m'
            ORDER BY timestamp ASC
            """
        ).fetchall()
    finally:
        conn.close()

    closes: dict[str, dict[datetime, float]] = {}
    for row in rows:
        record = dict(row)
        symbol = str(record.get("symbol") or "").strip().upper() or "unknown"
        ts = _parse_timestamp(record.get("timestamp"))
        close = _to_float(record.get("close"))
        if ts is None or close is None:
            continue
        closes.setdefault(symbol, {})[ts] = close
    return closes


def _new_fee_bucket() -> dict[str, Any]:
    return {"closed_trades": 0, "_bps_values": []}


def _finalize_fee_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    values: list[float] = bucket["_bps_values"]
    return {
        "closed_trades": int(bucket["closed_trades"]),
        "valid_fee_trades": len(values),
        "avg_entry_exit_fee_bps": (sum(values) / len(values)) if values else None,
        "min_fee_bps": min(values) if values else None,
        "max_fee_bps": max(values) if values else None,
    }


def build_execution_quality_from_db(
    db_path: str | Path = "data/atlas.db",
    since_exit_time: str | None = None,
) -> dict[str, Any]:
    """Build fee-consistency, fill-slippage, and exit-reason quality.

    ``since_exit_time`` (ISO-8601) keeps only closed trades whose
    parsed ``exit_time`` is at or after that instant. Fee bps per
    trade is ``fee / (2 * quantity * entry_price) * 10000`` over
    trades with a positive finite notional and finite fee. Slippage
    is adverse-vs-candle-close in bps against the ``1m`` candle at
    the exact entry/exit timestamp; unmatched sides are excluded
    from their averages (``None`` when nothing matched). Missing
    tables yield zeroed structures; a missing database file raises
    ``FileNotFoundError``.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    since = _parse_since(since_exit_time)

    trades = _read_closed_trades(path)
    candle_closes = _read_candle_closes(path)

    overall_fees = _new_fee_bucket()
    by_symbol_fees: dict[str, dict[str, Any]] = {}

    entry_slips: list[float] = []
    exit_slips: list[float] = []
    round_trip_slips: list[float] = []

    exit_reason_buckets: dict[str, dict[str, Any]] = {}

    for record in trades:
        exit_dt = _parse_timestamp(record.get("exit_time"))
        if since is not None and (exit_dt is None or exit_dt < since):
            continue
        entry_dt = _parse_timestamp(record.get("entry_time"))

        symbol = str(record.get("symbol") or "").strip().upper() or "unknown"
        side = str(record.get("side") or "").strip().upper()
        entry_price = _to_float(record.get("entry_price"))
        exit_price = _to_float(record.get("exit_price"))
        quantity = _to_float(record.get("quantity"))
        fee = _to_float(record.get("fee"))
        pnl = _to_float(record.get("pnl")) or 0.0

        # --- fee-rate consistency ---
        fee_bucket = by_symbol_fees.setdefault(symbol, _new_fee_bucket())
        fee_bucket["closed_trades"] += 1
        overall_fees["closed_trades"] += 1
        if quantity is not None and entry_price is not None and fee is not None:
            notional = quantity * entry_price
            if notional > 0.0:
                bps = fee / (2.0 * notional) * 10000.0
                fee_bucket["_bps_values"].append(float(bps))
                overall_fees["_bps_values"].append(float(bps))

        # --- candle fill slippage ---
        closes_for_symbol = candle_closes.get(symbol, {})
        entry_slip: float | None = None
        exit_slip: float | None = None

        if entry_dt is not None and entry_price is not None and side in ("LONG", "SHORT"):
            close = closes_for_symbol.get(entry_dt)
            if close is not None and close > 0.0:
                if side == "LONG":
                    entry_slip = (entry_price - close) / close * 10000.0
                else:
                    entry_slip = (close - entry_price) / close * 10000.0
        if exit_dt is not None and exit_price is not None and side in ("LONG", "SHORT"):
            close = closes_for_symbol.get(exit_dt)
            if close is not None and close > 0.0:
                if side == "LONG":
                    exit_slip = (close - exit_price) / close * 10000.0
                else:
                    exit_slip = (exit_price - close) / close * 10000.0

        if entry_slip is not None:
            entry_slips.append(float(entry_slip))
        if exit_slip is not None:
            exit_slips.append(float(exit_slip))
        if entry_slip is not None and exit_slip is not None:
            round_trip_slips.append(float(entry_slip) + float(exit_slip))

        # --- exit-reason quality ---
        reason = str(record.get("exit_reason") or "").strip() or "unknown"
        reason_bucket = exit_reason_buckets.setdefault(
            reason,
            {"trades": 0, "_pnl_sum": 0.0, "_fee_sum": 0.0, "_durations": []},
        )
        reason_bucket["trades"] += 1
        reason_bucket["_pnl_sum"] += pnl
        reason_bucket["_fee_sum"] += fee or 0.0
        if entry_dt is not None and exit_dt is not None and exit_dt >= entry_dt:
            reason_bucket["_durations"].append(
                (exit_dt - entry_dt).total_seconds()
            )

    exit_reason_quality: dict[str, Any] = {}
    for reason in sorted(exit_reason_buckets):
        bucket = exit_reason_buckets[reason]
        trades_count = int(bucket["trades"])
        durations: list[float] = bucket["_durations"]
        exit_reason_quality[reason] = {
            "trades": trades_count,
            "avg_pnl": (bucket["_pnl_sum"] / trades_count) if trades_count else None,
            "avg_fee": (bucket["_fee_sum"] / trades_count) if trades_count else None,
            "avg_duration_seconds": (
                sum(durations) / len(durations) if durations else None
            ),
        }

    return {
        "db_path": str(db_path),
        "since_exit_time": since_exit_time,
        "fee_rate_consistency": {
            "overall": _finalize_fee_bucket(overall_fees),
            "by_symbol": {
                symbol: _finalize_fee_bucket(by_symbol_fees[symbol])
                for symbol in sorted(by_symbol_fees)
            },
        },
        "candle_fill_slippage": {
            "matched_entries": len(entry_slips),
            "avg_entry_slippage_bps": (
                sum(entry_slips) / len(entry_slips) if entry_slips else None
            ),
            "matched_exits": len(exit_slips),
            "avg_exit_slippage_bps": (
                sum(exit_slips) / len(exit_slips) if exit_slips else None
            ),
            "avg_round_trip_slippage_bps": (
                sum(round_trip_slips) / len(round_trip_slips)
                if round_trip_slips
                else None
            ),
        },
        "exit_reason_quality": exit_reason_quality,
    }


def _fmt_bps(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.4f}"
    return "n/a"


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    return "n/a"


def _fmt_seconds(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.1f}s"
    return "n/a"


def _fee_row(label: str, bucket: dict[str, Any]) -> str:
    return (
        "| {label} | {closed} | {valid} | {avg} | {mn} | {mx} |".format(
            label=label,
            closed=bucket.get("closed_trades", 0),
            valid=bucket.get("valid_fee_trades", 0),
            avg=_fmt_bps(bucket.get("avg_entry_exit_fee_bps")),
            mn=_fmt_bps(bucket.get("min_fee_bps")),
            mx=_fmt_bps(bucket.get("max_fee_bps")),
        )
    )


def format_execution_quality_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
) -> str:
    """Format an execution-quality payload as Markdown summary tables."""
    fees = payload.get("fee_rate_consistency") or {}
    slippage = payload.get("candle_fill_slippage") or {}
    reasons = payload.get("exit_reason_quality") or {}

    lines = [
        "# ATLAS Fill Slippage & Execution Quality",
        "",
        f"Database: `{db_path}` (read-only)"
        + (
            f" | since_exit_time: `{payload.get('since_exit_time')}`"
            if payload.get("since_exit_time")
            else ""
        ),
        "",
        "> Read-only execution-quality analysis. No orders are issued "
        "and the source database was not modified.",
        "",
        "## Fee Rate Consistency (bps)",
        "",
        "| Scope | Closed trades | Valid fee trades | Avg fee bps | Min fee bps | Max fee bps |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
        _fee_row("overall", fees.get("overall") or {}),
    ]
    for symbol in sorted(fees.get("by_symbol") or {}):
        lines.append(_fee_row(symbol, fees["by_symbol"][symbol]))

    lines.extend(
        [
            "",
            "## Candle Fill Slippage (bps, adverse vs candle close)",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Matched entries | {slippage.get('matched_entries', 0)} |",
            f"| Avg entry slippage | {_fmt_bps(slippage.get('avg_entry_slippage_bps'))} |",
            f"| Matched exits | {slippage.get('matched_exits', 0)} |",
            f"| Avg exit slippage | {_fmt_bps(slippage.get('avg_exit_slippage_bps'))} |",
            f"| Avg round-trip slippage | {_fmt_bps(slippage.get('avg_round_trip_slippage_bps'))} |",
            "",
            "## Exit Reason Quality",
            "",
            "| Exit reason | Trades | Avg PnL | Avg fee | Avg duration |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    if reasons:
        for reason in sorted(reasons):
            bucket = reasons[reason]
            lines.append(
                "| {reason} | {trades} | {pnl} | {fee} | {dur} |".format(
                    reason=reason,
                    trades=bucket.get("trades", 0),
                    pnl=_fmt_money(bucket.get("avg_pnl")),
                    fee=_fmt_money(bucket.get("avg_fee")),
                    dur=_fmt_seconds(bucket.get("avg_duration_seconds")),
                )
            )
    else:
        lines.append("| (none) | 0 | n/a | n/a | n/a |")
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.execution_quality",
        description=(
            "Read-only fill slippage and execution-quality audit "
            "from trade_journal and 1m market_candles."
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
        "--json",
        action="store_true",
        help="Print deterministic JSON instead of Markdown tables.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns a process exit code."""
    args = _build_parser().parse_args(argv)
    payload = build_execution_quality_from_db(
        db_path=args.db,
        since_exit_time=args.since,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_execution_quality_markdown(payload, db_path=args.db), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
