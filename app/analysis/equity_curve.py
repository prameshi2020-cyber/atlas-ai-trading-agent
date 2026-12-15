"""Standalone, strictly read-only equity-curve / drawdown analyzer.

Reads ``CLOSED`` rows from ``trade_journal`` ordered by
``exit_time ASC, id ASC`` through a SQLite read-only URI connection
(``file:...?mode=ro``, ``uri=True``) — the conventions shared by
:mod:`app.analysis.symbol_breakdown` and
:mod:`app.analysis.regime_audit` — so the source database is never
modified and no ``-wal``/``-shm``/``-journal`` sidecars are created.

The equity curve starts at ``initial_equity`` and applies each
closed trade's net ``pnl`` in journal order. A drawdown episode
starts at the first trade whose ``equity`` falls below the running
peak and recovers when a trade's ``equity`` reaches or exceeds that
peak (the recovering trade counts in ``trades_in_episode``);
episodes still underwater at the end of the journal are reported
unrecovered with ``recovery_time=None``.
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

__all__ = ["build_equity_curve_from_db", "format_equity_curve_markdown", "main"]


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


def _validate_initial_equity(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("initial_equity must be a positive finite number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(
            "initial_equity must be a positive finite number"
        ) from None
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError("initial_equity must be a positive finite number")
    return number


def _validate_rolling_window(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("rolling_window must be a positive integer")
    return int(value)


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
            "SELECT * FROM trade_journal WHERE status = 'CLOSED' "
            "ORDER BY exit_time ASC, id ASC"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _zero_bucket() -> dict[str, Any]:
    return {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "win_rate": 0.0,
        "net_pnl": 0.0,
        "total_fees": 0.0,
        "gross_pnl": 0.0,
        "avg_pnl": 0.0,
        "avg_fee": 0.0,
    }


def _summarize_trades(trades: list[tuple[float, float]]) -> dict[str, Any]:
    """Summarize (pnl, fee) pairs into a rolling/summary bucket."""
    bucket = _zero_bucket()
    net_pnl = 0.0
    total_fees = 0.0
    for pnl, fee in trades:
        bucket["trades"] += 1
        if pnl > 0.0:
            bucket["wins"] += 1
        else:
            bucket["losses"] += 1
        net_pnl += pnl
        total_fees += fee
    count = int(bucket["trades"])
    bucket["win_rate"] = (float(bucket["wins"]) / count) if count else 0.0
    bucket["net_pnl"] = net_pnl
    bucket["total_fees"] = total_fees
    bucket["gross_pnl"] = net_pnl + total_fees
    bucket["avg_pnl"] = (net_pnl / count) if count else 0.0
    bucket["avg_fee"] = (total_fees / count) if count else 0.0
    return bucket


def _drawdown_pct(drawdown_abs: float, peak: float) -> float:
    if peak <= 0.0:
        return 0.0
    return drawdown_abs / peak * 100.0


def build_equity_curve_from_db(
    db_path: str | Path = "data/atlas.db",
    initial_equity: float = 10_000.0,
    rolling_window: int = 10,
    since_exit_time: str | None = None,
) -> dict[str, Any]:
    """Build a read-only equity curve from closed journal trades.

    Only ``trade_journal`` rows with ``status = 'CLOSED'`` are
    counted, in ``exit_time ASC, id ASC`` order. When
    ``since_exit_time`` is given (ISO-8601 string), rows are kept
    only when their parsed ``exit_time`` is at or after that instant
    (SQL order is preserved); the curve is then rebuilt from
    ``initial_equity`` over the filtered trades. A missing database
    raises ``FileNotFoundError``; a missing/empty ``trade_journal``
    yields empty curve/episode lists and zeroed rolling buckets.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    since = _parse_since(since_exit_time)
    start_equity = _validate_initial_equity(initial_equity)
    window = _validate_rolling_window(rolling_window)

    records = _read_closed_trades(path)

    selected: list[dict[str, Any]] = []
    for record in records:
        if since is not None:
            exit_dt = _parse_timestamp(record.get("exit_time"))
            if exit_dt is None or exit_dt < since:
                continue
        selected.append(record)

    curve: list[dict[str, Any]] = []
    episodes: list[dict[str, Any]] = []

    cum_net_pnl = 0.0
    cum_fees = 0.0
    equity = start_equity
    running_peak = start_equity
    max_drawdown_abs = 0.0
    max_drawdown_pct = 0.0

    open_episode: dict[str, Any] | None = None

    for record in selected:
        pnl = _to_float(record.get("pnl"))
        fee = _to_float(record.get("fee"))
        cum_net_pnl += pnl
        cum_fees += fee
        equity += pnl
        if equity > running_peak:
            running_peak = equity
        drawdown_abs = running_peak - equity
        drawdown_pct = _drawdown_pct(drawdown_abs, running_peak)
        if drawdown_abs > max_drawdown_abs:
            max_drawdown_abs = drawdown_abs
        if drawdown_pct > max_drawdown_pct:
            max_drawdown_pct = drawdown_pct

        exit_time = record.get("exit_time")
        point = {
            "trade_id": record.get("trade_id") or record.get("id"),
            "symbol": str(record.get("symbol") or "").strip().upper() or "unknown",
            "side": str(record.get("side") or "").strip().upper() or "unknown",
            "exit_time": exit_time if isinstance(exit_time, str) else None,
            "pnl": pnl,
            "fee": fee,
            "cum_net_pnl": cum_net_pnl,
            "cum_fees": cum_fees,
            "equity": equity,
            "running_peak": running_peak,
            "drawdown_abs": drawdown_abs,
            "drawdown_pct": drawdown_pct,
        }
        curve.append(point)

        if open_episode is None:
            # ``running_peak`` already folds this trade in; an episode
            # only starts when equity is below it, and that peak is
            # the episode peak.
            if equity < running_peak:
                open_episode = {
                    "peak_equity": running_peak,
                    "trough_equity": equity,
                    "drawdown_abs": running_peak - equity,
                    "drawdown_pct": _drawdown_pct(running_peak - equity, running_peak),
                    "start_time": point["exit_time"],
                    "trough_time": point["exit_time"],
                    "recovery_time": None,
                    "trades_in_episode": 1,
                    "recovered": False,
                }
        else:
            open_episode["trades_in_episode"] += 1
            if equity < open_episode["trough_equity"]:
                open_episode["trough_equity"] = equity
                open_episode["trough_time"] = point["exit_time"]
            if equity >= open_episode["peak_equity"]:
                peak_equity = float(open_episode["peak_equity"])
                trough_equity = float(open_episode["trough_equity"])
                open_episode["drawdown_abs"] = peak_equity - trough_equity
                open_episode["drawdown_pct"] = _drawdown_pct(
                    peak_equity - trough_equity, peak_equity
                )
                open_episode["recovery_time"] = point["exit_time"]
                open_episode["recovered"] = True
                episodes.append(open_episode)
                open_episode = None

    if open_episode is not None:
        peak_equity = float(open_episode["peak_equity"])
        trough_equity = float(open_episode["trough_equity"])
        open_episode["drawdown_abs"] = peak_equity - trough_equity
        open_episode["drawdown_pct"] = _drawdown_pct(
            peak_equity - trough_equity, peak_equity
        )
        episodes.append(open_episode)

    pnl_fee_pairs = [(p["pnl"], p["fee"]) for p in curve]
    if len(pnl_fee_pairs) > window:
        prior_pairs = pnl_fee_pairs[:-window]
        recent_pairs = pnl_fee_pairs[-window:]
    else:
        prior_pairs = []
        recent_pairs = list(pnl_fee_pairs)

    summary = _summarize_trades(pnl_fee_pairs)
    summary["initial_equity"] = start_equity
    summary["final_equity"] = equity
    summary["peak_equity"] = running_peak
    summary["max_drawdown_abs"] = max_drawdown_abs
    summary["max_drawdown_pct"] = max_drawdown_pct

    return {
        "db_path": str(db_path),
        "initial_equity": start_equity,
        "rolling_window": window,
        "since_exit_time": since_exit_time,
        "curve": curve,
        "drawdown_episodes": episodes,
        "rolling": {
            "recent_window": _summarize_trades(recent_pairs),
            "prior_trades": _summarize_trades(prior_pairs),
        },
        "summary": summary,
    }


def _fmt(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    return "n/a"


def _fmt_pct(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.4f}%"
    return "n/a"


def format_equity_curve_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
) -> str:
    """Format an equity-curve payload as Markdown tables."""
    summary = payload.get("summary") or {}
    lines = [
        "# ATLAS Equity Curve & Drawdowns",
        "",
        f"Database: `{db_path}` (read-only)"
        + (
            f" | since_exit_time: `{payload.get('since_exit_time')}`"
            if payload.get("since_exit_time")
            else ""
        )
        + f" | initial_equity: {_fmt(payload.get('initial_equity'))}"
        + f" | window: {payload.get('rolling_window')}",
        "",
        "> Read-only analysis. No orders are issued and the source "
        "database was not modified.",
        "",
        "## Summary",
        "",
        f"- Trades: {summary.get('trades', 0)}"
        f" | Final equity: {_fmt(summary.get('final_equity'))}"
        f" | Peak equity: {_fmt(summary.get('peak_equity'))}"
        f" | Max drawdown: {_fmt(summary.get('max_drawdown_abs'))}"
        f" ({_fmt_pct(summary.get('max_drawdown_pct'))})",
        "",
        "## Equity Curve",
        "",
        "| Trade | Symbol | Side | Exit time | PnL | Fee | Cum net PnL | Cum fees | Equity | Peak | Drawdown | Drawdown % |",
        "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    curve = payload.get("curve") or []
    if not curve:
        lines.append("| (none) |  |  |  | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0.0000% |")
    for point in curve:
        lines.append(
            "| {trade} | {symbol} | {side} | {exit} | {pnl} | {fee} | "
            "{cum} | {cum_fees} | {equity} | {peak} | {dd} | {ddpct} |".format(
                trade=point.get("trade_id"),
                symbol=point.get("symbol"),
                side=point.get("side"),
                exit=point.get("exit_time"),
                pnl=_fmt(point.get("pnl")),
                fee=_fmt(point.get("fee")),
                cum=_fmt(point.get("cum_net_pnl")),
                cum_fees=_fmt(point.get("cum_fees")),
                equity=_fmt(point.get("equity")),
                peak=_fmt(point.get("running_peak")),
                dd=_fmt(point.get("drawdown_abs")),
                ddpct=_fmt_pct(point.get("drawdown_pct")),
            )
        )

    lines.extend(
        [
            "",
            "## Drawdown Episodes",
            "",
            "| Peak | Trough | Drawdown | Drawdown % | Start | Trough time | Recovery | Trades | Recovered |",
            "| ---: | ---: | ---: | ---: | :--- | :--- | :--- | ---: | :--- |",
        ]
    )
    episodes = payload.get("drawdown_episodes") or []
    if not episodes:
        lines.append("| n/a | n/a | 0.00 | 0.0000% |  |  |  | 0 | no |")
    for episode in episodes:
        lines.append(
            "| {peak} | {trough} | {dd} | {ddpct} | {start} | {trough_t} | "
            "{recovery} | {trades} | {recovered} |".format(
                peak=_fmt(episode.get("peak_equity")),
                trough=_fmt(episode.get("trough_equity")),
                dd=_fmt(episode.get("drawdown_abs")),
                ddpct=_fmt_pct(episode.get("drawdown_pct")),
                start=episode.get("start_time"),
                trough_t=episode.get("trough_time"),
                recovery=episode.get("recovery_time"),
                trades=episode.get("trades_in_episode", 0),
                recovered="yes" if episode.get("recovered") else "no",
            )
        )

    rolling = payload.get("rolling") or {}
    lines.extend(
        [
            "",
            "## Rolling Comparison",
            "",
            "| Bucket | Trades | Wins | Losses | Win rate | Net PnL | Fees | Gross PnL | Avg PnL | Avg fee |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for label, key in (("prior_trades", "prior_trades"), ("recent_window", "recent_window")):
        bucket = rolling.get(key) or {}
        lines.append(
            "| {label} | {trades} | {wins} | {losses} | {win_rate:.4f} | "
            "{net} | {fees} | {gross} | {avg} | {avg_fee} |".format(
                label=label,
                trades=bucket.get("trades", 0),
                wins=bucket.get("wins", 0),
                losses=bucket.get("losses", 0),
                win_rate=float(bucket.get("win_rate") or 0.0),
                net=_fmt(bucket.get("net_pnl")),
                fees=_fmt(bucket.get("total_fees")),
                gross=_fmt(bucket.get("gross_pnl")),
                avg=_fmt(bucket.get("avg_pnl")),
                avg_fee=_fmt(bucket.get("avg_fee")),
            )
        )
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.equity_curve",
        description=(
            "Read-only equity curve and drawdown analysis from "
            "closed ATLAS journal trades."
        ),
    )
    parser.add_argument(
        "--db",
        default="data/atlas.db",
        help="Path to the ATLAS SQLite database (read-only; default: data/atlas.db).",
    )
    parser.add_argument(
        "--initial-equity",
        type=float,
        default=10_000.0,
        help="Starting equity for the curve (default: 10000).",
    )
    parser.add_argument(
        "--window",
        type=int,
        default=10,
        help="Rolling recent-trades window size (default: 10).",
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
    payload = build_equity_curve_from_db(
        db_path=args.db,
        initial_equity=args.initial_equity,
        rolling_window=args.window,
        since_exit_time=args.since,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_equity_curve_markdown(payload, db_path=args.db), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
