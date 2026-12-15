"""Standalone, strictly read-only per-symbol / per-side /
per-exit-reason trade breakdown analyzer for ATLAS.

Reads closed rows from ``trade_journal`` (``status = 'CLOSED'``)
through a SQLite read-only URI connection (``file:...?mode=ro``,
``uri=True``) — the same convention as
:mod:`app.analysis.report_exporter` — so the source database is
never modified and no ``-wal``/``-shm``/``-journal`` sidecars are
created. Grouping math matches the project definitions in
:mod:`app.analysis.operator_summary` (wins are ``pnl > 0``; here
losses are ``pnl <= 0`` per the breakdown contract).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

__all__ = ["build_trade_breakdown_from_db", "format_breakdown_markdown", "main"]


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
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _normalize_group(value: Any, *, upper: bool = False) -> str:
    text = "" if value is None else str(value).strip()
    if upper:
        text = text.upper()
    return text or "unknown"


def _hold_seconds(entry_time: Any, exit_time: Any) -> float | None:
    entry = _parse_timestamp(entry_time)
    exit_ = _parse_timestamp(exit_time)
    if entry is None or exit_ is None:
        return None
    seconds = (exit_ - entry).total_seconds()
    if seconds < 0.0:
        return None
    return float(seconds)


def _empty_bucket() -> dict[str, Any]:
    return {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "net_pnl": 0.0,
        "total_fees": 0.0,
        "_hold_total_seconds": 0.0,
        "_hold_count": 0,
    }


def _add_row(bucket: dict[str, Any], pnl: float, fee: float, hold: float | None) -> None:
    bucket["trades"] += 1
    if pnl > 0.0:
        bucket["wins"] += 1
    else:
        bucket["losses"] += 1
    bucket["net_pnl"] += pnl
    bucket["total_fees"] += fee
    if hold is not None:
        bucket["_hold_total_seconds"] += hold
        bucket["_hold_count"] += 1


def _finalize(buckets: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    finalized: dict[str, dict[str, Any]] = {}
    for key in sorted(buckets):
        bucket = buckets[key]
        trades = int(bucket["trades"])
        net_pnl = float(bucket["net_pnl"])
        total_fees = float(bucket["total_fees"])
        hold_count = int(bucket["_hold_count"])
        finalized[key] = {
            "trades": trades,
            "wins": int(bucket["wins"]),
            "losses": int(bucket["losses"]),
            "win_rate": (float(bucket["wins"]) / trades) if trades else 0.0,
            "net_pnl": net_pnl,
            "total_fees": total_fees,
            "gross_pnl": net_pnl + total_fees,
            "avg_pnl": (net_pnl / trades) if trades else 0.0,
            "avg_fee": (total_fees / trades) if trades else 0.0,
            "avg_hold_seconds": (
                float(bucket["_hold_total_seconds"]) / hold_count
                if hold_count
                else None
            ),
        }
    return finalized


def build_trade_breakdown_from_db(
    db_path: str | Path = "data/atlas.db",
    since_exit_time: str | None = None,
) -> dict[str, Any]:
    """Build read-only trade breakdowns grouped by symbol/side/exit reason.

    Only ``trade_journal`` rows with ``status = 'CLOSED'`` are counted.
    When ``since_exit_time`` is given (ISO-8601 string), rows are kept
    only when their parsed ``exit_time`` is at or after that instant;
    rows with unparseable ``exit_time`` cannot satisfy the filter and
    are excluded. Null/blank exit reasons normalize to ``"unknown"``.

    Returns ``{"by_symbol": {...}, "by_side": {...},
    "by_exit_reason": {...}}`` — empty dicts for an empty journal.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    since = _parse_since(since_exit_time)

    by_symbol: dict[str, dict[str, Any]] = {}
    by_side: dict[str, dict[str, Any]] = {}
    by_exit_reason: dict[str, dict[str, Any]] = {}

    conn = sqlite3.connect(_read_only_uri(path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "trade_journal" not in tables:
            return {
                "by_symbol": {},
                "by_side": {},
                "by_exit_reason": {},
            }
        rows = conn.execute(
            "SELECT * FROM trade_journal WHERE status = 'CLOSED'"
        ).fetchall()
    finally:
        conn.close()

    for row in rows:
        record = dict(row)
        if since is not None:
            exit_dt = _parse_timestamp(record.get("exit_time"))
            if exit_dt is None or exit_dt < since:
                continue

        pnl = _to_float(record.get("pnl"))
        fee = _to_float(record.get("fee"))
        hold = _hold_seconds(record.get("entry_time"), record.get("exit_time"))

        symbol = _normalize_group(record.get("symbol"), upper=True)
        side = _normalize_group(record.get("side"), upper=True)
        exit_reason = _normalize_group(record.get("exit_reason"))

        _add_row(by_symbol.setdefault(symbol, _empty_bucket()), pnl, fee, hold)
        _add_row(by_side.setdefault(side, _empty_bucket()), pnl, fee, hold)
        _add_row(
            by_exit_reason.setdefault(exit_reason, _empty_bucket()),
            pnl,
            fee,
            hold,
        )

    return {
        "by_symbol": _finalize(by_symbol),
        "by_side": _finalize(by_side),
        "by_exit_reason": _finalize(by_exit_reason),
    }


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    return "n/a"


def _fmt_hold(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.1f}"
    return "n/a"


def _format_section(title: str, groups: dict[str, Any]) -> list[str]:
    lines = [
        f"## {title}",
        "",
        "| Group | Trades | Wins | Losses | Win rate | Net PnL | Fees | Gross PnL | Avg PnL | Avg fee | Avg hold (s) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    if not groups:
        lines.append("| (none) | 0 | 0 | 0 | 0.0000 | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | n/a |")
    for key in sorted(groups):
        group = groups[key]
        lines.append(
            "| {key} | {trades} | {wins} | {losses} | {win_rate:.4f} | "
            "{net} | {fees} | {gross} | {avg_pnl} | {avg_fee} | {hold} |".format(
                key=key,
                trades=group.get("trades", 0),
                wins=group.get("wins", 0),
                losses=group.get("losses", 0),
                win_rate=float(group.get("win_rate") or 0.0),
                net=_fmt_money(group.get("net_pnl")),
                fees=_fmt_money(group.get("total_fees")),
                gross=_fmt_money(group.get("gross_pnl")),
                avg_pnl=_fmt_money(group.get("avg_pnl")),
                avg_fee=_fmt_money(group.get("avg_fee")),
                hold=_fmt_hold(group.get("avg_hold_seconds")),
            )
        )
    lines.append("")
    return lines


def format_breakdown_markdown(
    breakdown: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
    since_exit_time: str | None = None,
) -> str:
    """Format a breakdown dict as Markdown summary tables."""
    lines = [
        "# ATLAS Trade Breakdown",
        "",
        f"Database: `{db_path}`"
        + (f" | since_exit_time: `{since_exit_time}`" if since_exit_time else ""),
        "",
        "> Read-only breakdown of closed trades. No orders were issued "
        "and the source database was not modified.",
        "",
    ]
    lines.extend(
        _format_section("By Symbol", breakdown.get("by_symbol") or {})
    )
    lines.extend(_format_section("By Side", breakdown.get("by_side") or {}))
    lines.extend(
        _format_section(
            "By Exit Reason", breakdown.get("by_exit_reason") or {}
        )
    )
    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.symbol_breakdown",
        description=(
            "Read-only per-symbol / per-side / per-exit-reason trade "
            "breakdown for closed ATLAS journal trades."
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
    breakdown = build_trade_breakdown_from_db(
        db_path=args.db,
        since_exit_time=args.since,
    )
    if args.json:
        print(
            json.dumps(
                breakdown, indent=2, sort_keys=True, allow_nan=False
            )
        )
    else:
        print(
            format_breakdown_markdown(
                breakdown, db_path=args.db, since_exit_time=args.since
            ),
            end="",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
