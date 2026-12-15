"""Standalone, strictly read-only deferred execution intent auditor.

Reads ``pending_intents`` (schema in
:func:`app.database.models.initialize_pending_intents_database`)
through a SQLite read-only URI connection (``file:...?mode=ro``,
``uri=True``) — the same convention as
:mod:`app.analysis.symbol_breakdown` — so the source database is
never modified and no ``-wal``/``-shm``/``-journal`` sidecars are
created. A missing or empty table yields empty structures rather
than an error. Statuses follow ``app.trading.intent_manager``
(``PENDING``, ``EXECUTING``, ``EXECUTED``, ``EXPIRED``, ``CANCELLED``,
``FAILED``); grouping is case-insensitive via upper-casing.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

__all__ = ["build_intent_audit_from_db", "format_intent_audit_markdown", "main"]

_REJECTED_STATUSES = ("FAILED", "EXPIRED")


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


def _parse_since(since_created_at: str | None) -> datetime | None:
    if since_created_at is None:
        return None
    if not isinstance(since_created_at, str) or not since_created_at.strip():
        raise ValueError(
            "since_created_at must be a non-empty ISO-8601 string or None"
        )
    parsed = _parse_timestamp(since_created_at)
    if parsed is None:
        raise ValueError(
            f"since_created_at is not a valid ISO-8601 timestamp: "
            f"{since_created_at!r}"
        )
    return parsed


def _normalize(value: Any, *, upper: bool = False) -> str:
    text = "" if value is None else str(value).strip()
    if upper:
        text = text.upper()
    return text


def _empty_audit() -> dict[str, Any]:
    return {
        "total_intents": 0,
        "by_status": {},
        "by_symbol": {},
        "rejection_reasons": [],
        "execution_latency_seconds": {
            "count": 0,
            "avg": None,
            "min": None,
            "max": None,
        },
    }


def build_intent_audit_from_db(
    db_path: str | Path = "data/atlas.db",
    since_created_at: str | None = None,
) -> dict[str, Any]:
    """Build a read-only audit of deferred execution intents.

    Reads ``pending_intents``; a missing or empty table returns the
    empty audit structures. When ``since_created_at`` is given
    (ISO-8601 string), only rows whose parsed ``created_at`` is at or
    after that instant are counted (rows with unparseable
    ``created_at`` cannot satisfy the filter and are excluded).

    Returns ``total_intents``, ``by_status`` counts, ``by_symbol``
    (per-symbol status counts), ``rejection_reasons`` (FAILED +
    EXPIRED rows grouped by normalized ``reason``, blank/null ->
    ``"unspecified"``, ranked by count desc then reason asc, with
    ``count`` and ``percentage`` of rejected intents), and
    ``execution_latency_seconds`` (``count``/``avg``/``min``/``max``
    of ``executed_at - created_at`` for EXECUTED intents with valid
    ISO timestamps; ``avg``/``min``/``max`` are ``None`` when none).
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    since = _parse_since(since_created_at)

    conn = sqlite3.connect(_read_only_uri(path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "pending_intents" not in tables:
            return _empty_audit()
        rows = conn.execute("SELECT * FROM pending_intents").fetchall()
    finally:
        conn.close()

    by_status: dict[str, int] = {}
    by_symbol: dict[str, dict[str, int]] = {}
    rejection_counts: dict[str, int] = {}
    latencies: list[float] = []
    total = 0

    for row in rows:
        record = dict(row)

        if since is not None:
            created_dt = _parse_timestamp(record.get("created_at"))
            if created_dt is None or created_dt < since:
                continue

        total += 1
        status = _normalize(record.get("status"), upper=True) or "unknown"
        symbol = _normalize(record.get("symbol"), upper=True) or "unknown"

        by_status[status] = by_status.get(status, 0) + 1
        symbol_counts = by_symbol.setdefault(symbol, {})
        symbol_counts[status] = symbol_counts.get(status, 0) + 1

        if status in _REJECTED_STATUSES:
            reason = _normalize(record.get("reason")) or "unspecified"
            rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

        if status == "EXECUTED":
            created_dt = _parse_timestamp(record.get("created_at"))
            executed_dt = _parse_timestamp(record.get("executed_at"))
            if created_dt is not None and executed_dt is not None:
                latency = (executed_dt - created_dt).total_seconds()
                if latency >= 0.0:
                    latencies.append(float(latency))

    rejected_total = sum(rejection_counts.values())
    rejection_reasons = [
        {
            "reason": reason,
            "count": count,
            "percentage": (count / rejected_total * 100.0) if rejected_total else 0.0,
        }
        for reason, count in sorted(
            rejection_counts.items(), key=lambda item: (-item[1], item[0])
        )
    ]

    if latencies:
        latency_summary: dict[str, Any] = {
            "count": len(latencies),
            "avg": sum(latencies) / len(latencies),
            "min": min(latencies),
            "max": max(latencies),
        }
    else:
        latency_summary = {"count": 0, "avg": None, "min": None, "max": None}

    return {
        "total_intents": total,
        "by_status": {key: by_status[key] for key in sorted(by_status)},
        "by_symbol": {
            symbol: {
                status: by_symbol[symbol][status]
                for status in sorted(by_symbol[symbol])
            }
            for symbol in sorted(by_symbol)
        },
        "rejection_reasons": rejection_reasons,
        "execution_latency_seconds": latency_summary,
    }


def _fmt_seconds(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}s"
    return "n/a"


def format_intent_audit_markdown(
    audit: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
    since_created_at: str | None = None,
) -> str:
    """Format an intent audit dict as Markdown summary tables."""
    by_status = audit.get("by_status") or {}
    by_symbol = audit.get("by_symbol") or {}
    rejection_reasons = audit.get("rejection_reasons") or []
    latency = audit.get("execution_latency_seconds") or {}

    lines = [
        "# ATLAS Deferred Execution Intent Audit",
        "",
        f"Database: `{db_path}`"
        + (f" | since_created_at: `{since_created_at}`" if since_created_at else ""),
        "",
        "> Read-only audit of persisted execution intents. No orders "
        "were issued and the source database was not modified.",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Total intents | {audit.get('total_intents', 0)} |",
        "",
        "## By Status",
        "",
        "| Status | Count |",
        "| :--- | ---: |",
    ]
    if by_status:
        for status in sorted(by_status):
            lines.append(f"| {status} | {by_status[status]} |")
    else:
        lines.append("| (none) | 0 |")

    statuses = sorted({s for counts in by_symbol.values() for s in counts})
    lines.extend(["", "## By Symbol", ""])
    if by_symbol and statuses:
        header = "| Symbol | " + " | ".join(statuses) + " | Total |"
        separator = "| :--- |" + " ---: |" * len(statuses) + " ---: |"
        lines.extend([header, separator])
        for symbol in sorted(by_symbol):
            counts = by_symbol[symbol]
            cells = " | ".join(str(int(counts.get(s, 0))) for s in statuses)
            lines.append(
                f"| {symbol} | {cells} | {sum(int(c) for c in counts.values())} |"
            )
    else:
        lines.append("| (none) | 0 |")

    lines.extend(
        [
            "",
            "## Rejection Reasons (FAILED / EXPIRED)",
            "",
            "| Reason | Count | % of rejected |",
            "| :--- | ---: | ---: |",
        ]
    )
    if rejection_reasons:
        for entry in rejection_reasons:
            percentage = entry.get("percentage")
            percentage_text = (
                f"{float(percentage):.2f}%"
                if isinstance(percentage, (int, float))
                and not isinstance(percentage, bool)
                else "n/a"
            )
            lines.append(
                f"| {entry.get('reason', '')} | {entry.get('count', 0)} | "
                f"{percentage_text} |"
            )
    else:
        lines.append("| (none) | 0 | n/a |")

    lines.extend(
        [
            "",
            "## Execution Latency",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Executed intents sampled | {latency.get('count', 0)} |",
            f"| Average latency | {_fmt_seconds(latency.get('avg'))} |",
            f"| Minimum latency | {_fmt_seconds(latency.get('min'))} |",
            f"| Maximum latency | {_fmt_seconds(latency.get('max'))} |",
            "",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.intent_audit",
        description=(
            "Read-only audit of deferred execution intents "
            "(pending_intents): status/symbol counts, rejection "
            "reasons, and execution latency."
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
            "Optional ISO-8601 created_at filter, e.g. "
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
    audit = build_intent_audit_from_db(
        db_path=args.db,
        since_created_at=args.since,
    )
    if args.json:
        print(json.dumps(audit, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(
            format_intent_audit_markdown(
                audit, db_path=args.db, since_created_at=args.since
            ),
            end="",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
