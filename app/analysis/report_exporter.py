"""Standalone, strictly read-only soak-run / operator summary exporter.

Builds a point-in-time operator report from an ATLAS SQLite database
without mutating it:

* Journal-derived metrics (trade quality, expectancy, profit factor,
  payoff ratio, friction breakdown, drawdown, intent status counts)
  are reused from
  :func:`app.analysis.operator_summary.build_journal_summary_from_db`
  rather than duplicating its SQL.
* Any tables read directly by this module (``risk_state``, open
  ``positions``, ``paper_account`` cash) are opened strictly in
  SQLite read-only URI mode (``file:...?mode=ro``, ``uri=True``).
  Missing tables in minimal test databases are handled gracefully.

Two timestamped artifacts are written into the output directory:
a deterministic JSON document (``indent=2``, dataclass- and
NaN/Inf-safe, dumped with ``allow_nan=False``) and a Markdown
operator report with summary tables.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.analysis.operator_summary import build_journal_summary_from_db

__all__ = ["export_soak_report", "main"]


def _json_safe(value: Any) -> Any:
    """Recursively convert a value to strict-JSON-safe data.

    Dataclasses become dicts, tuples/sets become lists, dict keys are
    stringified, and non-finite floats fail closed: ``NaN`` and
    ``-inf`` become ``None`` while ``+inf`` (an unbounded profit
    factor) becomes the string ``"inf"``. The result always dumps
    cleanly with ``allow_nan=False``.
    """
    if is_dataclass(value) and not isinstance(value, type):
        return _json_safe(asdict(value))
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    if isinstance(value, float):
        if math.isnan(value) or value == -math.inf:
            return None
        if value == math.inf:
            return "inf"
        return value
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _read_only_uri(db_path: Path) -> str:
    """Build a SQLite ``mode=ro`` URI with percent-encoded specials."""
    abs_path = db_path.resolve()
    posix_path = abs_path.as_posix()
    if posix_path.startswith("//?/"):
        posix_path = posix_path[4:]
    quoted = quote(posix_path, safe="/:")
    return f"file:{quoted}?mode=ro"


def _read_snapshot(db_path: Path) -> dict[str, Any]:
    """Read risk_state / positions / paper_account strictly read-only.

    Absent tables yield ``None`` / ``[]`` so minimal databases holding
    only ``trade_journal`` / ``pending_intents`` export cleanly.
    """
    snapshot: dict[str, Any] = {
        "tables_present": [],
        "risk_state": None,
        "open_positions": [],
        "paper_account": None,
        "cash": None,
    }

    conn = sqlite3.connect(_read_only_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        snapshot["tables_present"] = sorted(tables)

        if "risk_state" in tables:
            row = conn.execute(
                "SELECT * FROM risk_state LIMIT 1"
            ).fetchone()
            if row is not None:
                risk_state = dict(row)
                if isinstance(risk_state.get("halted"), int) and not isinstance(
                    risk_state.get("halted"), bool
                ):
                    risk_state["halted"] = bool(risk_state["halted"])
                snapshot["risk_state"] = risk_state

        if "positions" in tables:
            try:
                rows = conn.execute(
                    "SELECT * FROM positions ORDER BY symbol"
                ).fetchall()
            except sqlite3.Error:
                rows = conn.execute("SELECT * FROM positions").fetchall()
            snapshot["open_positions"] = [dict(row) for row in rows]

        if "paper_account" in tables:
            row = conn.execute(
                "SELECT * FROM paper_account LIMIT 1"
            ).fetchone()
            if row is not None:
                account = dict(row)
                snapshot["paper_account"] = account
                cash = account.get("cash")
                if isinstance(cash, (int, float)) and not isinstance(cash, bool):
                    snapshot["cash"] = float(cash)
    finally:
        conn.close()

    return snapshot


def _fmt_ratio(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return "n/a"
        return f"{float(value):.4f}"
    if value == "inf":
        return "inf"
    return "n/a"


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return "n/a"
        return f"{float(value):.2f}"
    return "n/a"


def _fmt_value(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return _fmt_money(value)
    return str(value)


def _build_markdown(payload: dict[str, Any]) -> str:
    generated_at = payload.get("generated_at", "")
    db_path = payload.get("db_path", "")
    risk_state = payload.get("risk_state") or {}
    cash = payload.get("cash")
    positions = payload.get("open_positions") or []
    tables_present = payload.get("tables_present") or []
    quality = payload.get("trade_quality") or {}
    expectancy = quality.get("expectancy") or {}
    drawdown = quality.get("drawdown") or {}
    friction = payload.get("friction") or {}
    intent_counts = payload.get("intent_counts") or {}

    lines: list[str] = [
        "# ATLAS Soak Run — Operator Summary Report",
        "",
        f"Generated at: `{generated_at}` | Database: `{db_path}`",
        "",
        "> Read-only export. No orders were issued and the source "
        "database was not modified.",
        "",
        "## Account & Risk State",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Cash (paper_account) | {_fmt_money(cash)} |",
        f"| Open positions | {len(positions)} |",
    ]
    risk_field_order = (
        "equity_peak",
        "day_start_equity",
        "last_known_equity",
        "realized_daily_pnl",
        "concurrent_positions",
        "current_day",
        "halted",
        "halt_reason",
    )
    ordered_keys = [k for k in risk_field_order if k in risk_state]
    ordered_keys += sorted(
        k for k in risk_state if k not in risk_field_order and k != "id"
    )
    if ordered_keys:
        for key in ordered_keys:
            lines.append(f"| {key} | {_fmt_value(risk_state.get(key))} |")
    else:
        lines.append("| Risk state | n/a (no risk_state row) |")
    if "risk_state" not in tables_present:
        lines.append("| Risk state table | not present in database |")

    win_rate = expectancy.get("win_rate")
    win_rate_text = (
        f"{float(win_rate) * 100.0:.2f}%"
        if isinstance(win_rate, (int, float)) and not isinstance(win_rate, bool)
        else "n/a"
    )
    lines.extend(
        [
            "",
            "## Trade Quality & Expectancy",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Closed trades | {quality.get('closed_trades', 0)} |",
            f"| Wins | {expectancy.get('wins', 0)} |",
            f"| Losses | {expectancy.get('losses', 0)} |",
            f"| Win rate | {win_rate_text} |",
            f"| Expectancy per trade | {_fmt_money(expectancy.get('expectancy'))} |",
            f"| Avg win | {_fmt_money(expectancy.get('avg_win'))} |",
            f"| Avg loss | {_fmt_money(expectancy.get('avg_loss'))} |",
            f"| Profit factor | {_fmt_ratio(quality.get('profit_factor'))} |",
            f"| Payoff ratio | {_fmt_ratio(quality.get('payoff_ratio'))} |",
            f"| Max drawdown | {_fmt_money(drawdown.get('max_drawdown'))} |",
            f"| Peak equity | {_fmt_money(drawdown.get('peak_equity'))} |",
            f"| Trough equity | {_fmt_money(drawdown.get('trough_equity'))} |",
            "",
            "## Friction Breakdown",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Trades | {int(friction.get('trades', 0)) if isinstance(friction.get('trades'), (int, float)) else 0} |",
            f"| Total fees | {_fmt_money(friction.get('total_fees'))} |",
            f"| Total slippage | {_fmt_money(friction.get('total_slippage'))} |",
            f"| Total friction | {_fmt_money(friction.get('total_friction'))} |",
            f"| Avg friction per trade | {_fmt_money(friction.get('avg_friction_per_trade'))} |",
            "",
            "## Intent Counts",
            "",
            "| Status | Count |",
            "| :--- | ---: |",
        ]
    )
    if intent_counts:
        for status in sorted(intent_counts):
            lines.append(f"| {status} | {intent_counts[status]} |")
    else:
        lines.append("| (none) | 0 |")

    lines.extend(
        [
            "",
            "## Open Positions",
            "",
        ]
    )
    if "positions" not in tables_present:
        lines.append(
            "No `positions` table present in this database; "
            "no open-position snapshot available."
        )
    elif not positions:
        lines.append("No open positions.")
    else:
        lines.extend(
            [
                "| Symbol | Side | Quantity | Entry price | Stop price | Trade ID |",
                "| :--- | :--- | ---: | ---: | ---: | :--- |",
            ]
        )
        for position in positions:
            lines.append(
                "| {symbol} | {side} | {quantity} | {entry} | {stop} | {trade} |".format(
                    symbol=_fmt_value(position.get("symbol")),
                    side=_fmt_value(position.get("side")),
                    quantity=_fmt_value(position.get("quantity")),
                    entry=_fmt_money(position.get("entry_price")),
                    stop=_fmt_money(position.get("stop_price")),
                    trade=_fmt_value(position.get("trade_id")),
                )
            )

    lines.append("")
    return "\n".join(lines)


def export_soak_report(
    db_path: str | Path = "data/atlas.db",
    output_dir: str | Path = "reports",
    prefix: str = "soak_report",
) -> dict[str, Path]:
    """Export a read-only soak-run operator summary (JSON + Markdown).

    Returns ``{"json": <path>, "markdown": <path>}`` for the two
    timestamped artifacts written into ``output_dir`` (created if
    needed). The source database is only read: direct table snapshots
    use SQLite ``mode=ro`` URI connections, and journal metrics are
    reused from ``build_journal_summary_from_db``.
    """
    db_file = Path(db_path)
    if not db_file.exists():
        raise FileNotFoundError(f"Database not found: {db_file}")

    clean_prefix = Path(str(prefix)).name.strip()
    if not clean_prefix:
        raise ValueError("prefix must be a non-empty file name prefix")

    generated_at = datetime.now(timezone.utc)
    stamp = generated_at.strftime("%Y%m%d_%H%M%S")

    summary = build_journal_summary_from_db(db_file)
    snapshot = _read_snapshot(db_file)

    intent_counts = dict(summary.get("intents_by_status") or {})

    payload: dict[str, Any] = {
        "generated_at": generated_at.isoformat(),
        "db_path": str(db_path),
        "prefix": clean_prefix,
        "tables_present": snapshot["tables_present"],
        "summary": summary,
        "account": {
            "cash": snapshot["cash"],
            "paper_account": snapshot["paper_account"],
            "risk_state": snapshot["risk_state"],
        },
        "cash": snapshot["cash"],
        "paper_account": snapshot["paper_account"],
        "risk_state": snapshot["risk_state"],
        "open_positions": snapshot["open_positions"],
        "open_positions_count": len(snapshot["open_positions"]),
        "trade_quality": {
            "closed_trades": summary.get("closed_trades", 0),
            "expectancy": summary.get("expectancy") or {},
            "profit_factor": summary.get("profit_factor"),
            "payoff_ratio": summary.get("payoff_ratio"),
            "drawdown": summary.get("drawdown"),
        },
        "friction": summary.get("friction") or {},
        "intent_counts": intent_counts,
        "intents_by_status": intent_counts,
    }
    safe_payload = _json_safe(payload)

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    json_path = out_dir / f"{clean_prefix}_{stamp}.json"
    markdown_path = out_dir / f"{clean_prefix}_{stamp}.md"

    json_text = json.dumps(
        safe_payload, indent=2, sort_keys=True, allow_nan=False
    )
    json_path.write_text(json_text + "\n", encoding="utf-8")
    markdown_path.write_text(
        _build_markdown(safe_payload), encoding="utf-8"
    )

    return {"json": json_path, "markdown": markdown_path}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.report_exporter",
        description=(
            "Export a strictly read-only ATLAS soak-run operator "
            "summary report (JSON + Markdown) from a SQLite database."
        ),
    )
    parser.add_argument(
        "--db",
        default="data/atlas.db",
        help="Path to the ATLAS SQLite database (read-only; default: data/atlas.db).",
    )
    parser.add_argument(
        "--out-dir",
        default="reports",
        help="Output directory for the report artifacts (default: reports).",
    )
    parser.add_argument(
        "--prefix",
        default="soak_report",
        help="File-name prefix for the timestamped artifacts (default: soak_report).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: export the soak report and print artifact paths."""
    args = _build_parser().parse_args(argv)
    paths = export_soak_report(
        db_path=args.db,
        output_dir=args.out_dir,
        prefix=args.prefix,
    )
    print(paths["json"])
    print(paths["markdown"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
