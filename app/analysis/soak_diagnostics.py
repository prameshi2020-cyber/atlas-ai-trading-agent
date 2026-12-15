"""Standalone, strictly read-only Unified Soak Diagnostics aggregator.

Composes the existing read-only analysis modules into a single
executive diagnostic report without modifying any of them and
without duplicating their SQL:

* :func:`app.analysis.operator_summary.build_journal_summary_from_db`
  — overall expectancy, profit factor, friction, drawdown
* :func:`app.analysis.symbol_breakdown.build_trade_breakdown_from_db`
  — by symbol / side / exit reason
* :func:`app.analysis.intent_audit.build_intent_audit_from_db`
  — intent statuses & top rejection reasons
* :func:`app.analysis.friction_breakeven.build_friction_breakeven_from_db`
  — round-trip breakeven vs 1m/5m/15m ATR ratios
* :func:`app.analysis.trade_excursion.build_trade_excursion_from_db`
  — MFE/MAE & losers reaching breakeven %
* :func:`app.analysis.regime_audit.build_regime_audit_from_db`
  — UTC sessions & volatility regimes
* :func:`app.analysis.execution_quality.build_execution_quality_from_db`
  — realized fee bps & candle fill slippage bps
* :func:`app.analysis.equity_curve.build_equity_curve_from_db`
  — drawdown episodes & rolling window comparison

Every section is opened by its owning module in SQLite read-only
URI mode (``file:...?mode=ro``, ``uri=True``), so the source
database is never modified. All outputs are sanitized to
strict-JSON-safe data (dataclasses become dicts; ``NaN``/``-inf``
become ``None`` and ``+inf`` becomes ``"inf"`` — the convention
from :mod:`app.analysis.report_exporter`), so
``json.dumps(..., allow_nan=False)`` always succeeds.

``since_exit_time`` is forwarded to each section that accepts a
time filter (the intent audit interprets it against
``created_at``). The journal summary and friction breakeven
builders accept no time filter and always cover the full journal.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from app.analysis.equity_curve import build_equity_curve_from_db
from app.analysis.execution_quality import build_execution_quality_from_db
from app.analysis.friction_breakeven import build_friction_breakeven_from_db
from app.analysis.intent_audit import build_intent_audit_from_db
from app.analysis.operator_summary import build_journal_summary_from_db
from app.analysis.regime_audit import build_regime_audit_from_db
from app.analysis.symbol_breakdown import build_trade_breakdown_from_db
from app.analysis.trade_excursion import build_trade_excursion_from_db

__all__ = [
    "build_soak_diagnostics_from_db",
    "format_soak_diagnostics_markdown",
    "main",
]


def _json_safe(value: Any) -> Any:
    """Recursively convert a value to strict-JSON-safe data.

    Dataclasses become dicts, tuples/sets become lists, dict keys are
    stringified, and non-finite floats fail closed: ``NaN`` and
    ``-inf`` become ``None`` while ``+inf`` becomes the string
    ``"inf"``. The result always dumps cleanly with
    ``allow_nan=False``.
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


def _build_highlights(
    *,
    journal_summary: dict[str, Any],
    intent_audit: dict[str, Any],
    friction_breakeven: dict[str, Any],
    trade_excursion: dict[str, Any],
    execution_quality: dict[str, Any],
    equity_curve: dict[str, Any],
) -> dict[str, Any]:
    """Extract executive headline metrics from the sanitized sections."""
    expectancy = journal_summary.get("expectancy") or {}
    drawdown = journal_summary.get("drawdown") or {}
    equity_summary = equity_curve.get("summary") or {}
    excursion_overall = trade_excursion.get("overall") or {}
    fee_overall = (execution_quality.get("fee_rate_consistency") or {}).get(
        "overall"
    ) or {}
    slippage = execution_quality.get("candle_fill_slippage") or {}
    return {
        "closed_trades": journal_summary.get("closed_trades", 0),
        "equity_curve_trades": equity_summary.get("trades", 0),
        "win_rate": expectancy.get("win_rate"),
        "expectancy": expectancy.get("expectancy"),
        "profit_factor": journal_summary.get("profit_factor"),
        "payoff_ratio": journal_summary.get("payoff_ratio"),
        "max_drawdown": drawdown.get("max_drawdown"),
        "final_equity": equity_summary.get("final_equity"),
        "peak_equity": equity_summary.get("peak_equity"),
        "max_drawdown_pct": equity_summary.get("max_drawdown_pct"),
        "configured_round_trip_breakeven_pct": friction_breakeven.get(
            "configured_round_trip_breakeven_pct"
        ),
        "total_intents": intent_audit.get("total_intents", 0),
        "avg_fee_bps": fee_overall.get("avg_entry_exit_fee_bps"),
        "avg_round_trip_slippage_bps": slippage.get(
            "avg_round_trip_slippage_bps"
        ),
        "losers_reached_breakeven_pct": excursion_overall.get(
            "losers_reached_breakeven_pct"
        ),
    }


def build_soak_diagnostics_from_db(
    db_path: str | Path = "data/atlas.db",
    since_exit_time: str | None = None,
    initial_equity: float = 10_000.0,
    rolling_window: int = 10,
) -> dict[str, Any]:
    """Build the unified soak diagnostics payload (strictly read-only).

    Composes the eight section builders listed in the module
    docstring over the same database. A missing database raises
    ``FileNotFoundError``; invalid ``since_exit_time`` /
    ``initial_equity`` / ``rolling_window`` raise ``ValueError``;
    missing/empty tables yield each section's zeroed structures.
    The returned payload is fully sanitized, so
    ``json.dumps(payload, sort_keys=True, allow_nan=False)``
    always succeeds.

    ``summary`` is an alias of ``journal_summary`` (the
    operator-summary section) and ``symbol_breakdown`` is an alias
    of ``trade_breakdown``, mirroring the naming used by
    :mod:`app.analysis.report_exporter`.
    """
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")
    start_equity = _validate_initial_equity(initial_equity)
    window = _validate_rolling_window(rolling_window)
    if since_exit_time is not None and (
        not isinstance(since_exit_time, str) or not since_exit_time.strip()
    ):
        raise ValueError(
            "since_exit_time must be a non-empty ISO-8601 string or None"
        )

    journal_summary = _json_safe(
        build_journal_summary_from_db(path, initial_equity=start_equity)
    )
    trade_breakdown = _json_safe(
        build_trade_breakdown_from_db(path, since_exit_time=since_exit_time)
    )
    intent_audit = _json_safe(
        build_intent_audit_from_db(path, since_created_at=since_exit_time)
    )
    friction_breakeven = _json_safe(build_friction_breakeven_from_db(path))
    trade_excursion = _json_safe(
        build_trade_excursion_from_db(path, since_exit_time=since_exit_time)
    )
    regime_audit = _json_safe(
        build_regime_audit_from_db(path, since_exit_time=since_exit_time)
    )
    execution_quality = _json_safe(
        build_execution_quality_from_db(path, since_exit_time=since_exit_time)
    )
    equity_curve = _json_safe(
        build_equity_curve_from_db(
            path,
            initial_equity=start_equity,
            rolling_window=window,
            since_exit_time=since_exit_time,
        )
    )

    highlights = _build_highlights(
        journal_summary=journal_summary,
        intent_audit=intent_audit,
        friction_breakeven=friction_breakeven,
        trade_excursion=trade_excursion,
        execution_quality=execution_quality,
        equity_curve=equity_curve,
    )

    return {
        "db_path": str(db_path),
        "since_exit_time": since_exit_time,
        "initial_equity": start_equity,
        "rolling_window": window,
        "highlights": highlights,
        "journal_summary": journal_summary,
        "summary": journal_summary,
        "trade_breakdown": trade_breakdown,
        "symbol_breakdown": trade_breakdown,
        "intent_audit": intent_audit,
        "friction_breakeven": friction_breakeven,
        "trade_excursion": trade_excursion,
        "regime_audit": regime_audit,
        "execution_quality": execution_quality,
        "equity_curve": equity_curve,
    }


def _fmt_money(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return "n/a"
        return f"{float(value):.2f}"
    if value == "inf":
        return "inf"
    return "n/a"


def _fmt_ratio(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return "n/a"
        return f"{float(value):.4f}"
    if value == "inf":
        return "inf"
    return "n/a"


def _fmt_pct(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return "n/a"
        return f"{float(value):.4f}%"
    return "n/a"


def _fmt_value(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return _fmt_ratio(value)
    return str(value)


def format_soak_diagnostics_markdown(
    payload: dict[str, Any],
    *,
    db_path: str | Path = "data/atlas.db",
) -> str:
    """Format a unified soak diagnostics payload as a Markdown report."""
    highlights = payload.get("highlights") or {}
    journal = payload.get("journal_summary") or {}
    expectancy = journal.get("expectancy") or {}
    drawdown = journal.get("drawdown") or {}
    friction_summary = journal.get("friction") or {}
    breakdown = payload.get("trade_breakdown") or {}
    by_symbol = breakdown.get("by_symbol") or {}
    intent = payload.get("intent_audit") or {}
    intent_by_status = intent.get("by_status") or {}
    rejection_reasons = intent.get("rejection_reasons") or []
    friction_be = payload.get("friction_breakeven") or {}
    realized = friction_be.get("realized_journal_friction") or {}
    realized_overall = realized.get("overall") or {}
    volatility = friction_be.get("volatility_vs_friction") or {}
    excursion = payload.get("trade_excursion") or {}
    excursion_overall = excursion.get("overall") or {}
    regime = payload.get("regime_audit") or {}
    by_session = regime.get("by_session") or {}
    by_regime = regime.get("by_volatility_regime") or {}
    execution = payload.get("execution_quality") or {}
    fee_overall = (execution.get("fee_rate_consistency") or {}).get("overall") or {}
    slippage = execution.get("candle_fill_slippage") or {}
    exit_quality = execution.get("exit_reason_quality") or {}
    equity = payload.get("equity_curve") or {}
    equity_summary = equity.get("summary") or {}
    episodes = equity.get("drawdown_episodes") or []
    rolling = equity.get("rolling") or {}

    lines = [
        "# ATLAS Unified Soak Diagnostics",
        "",
        f"Database: `{db_path}` (read-only)"
        + (
            f" | since_exit_time: `{payload.get('since_exit_time')}`"
            if payload.get("since_exit_time")
            else ""
        )
        + f" | initial_equity: {_fmt_money(payload.get('initial_equity'))}"
        + f" | rolling_window: {payload.get('rolling_window')}",
        "",
        "> Read-only executive diagnostics composed from the existing "
        "analysis modules. No orders are issued and the source "
        "database was not modified.",
        "",
        "## Executive Summary",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Closed trades (journal summary) | {highlights.get('closed_trades', 0)} |",
        f"| Equity-curve trades | {highlights.get('equity_curve_trades', 0)} |",
        f"| Win rate | {_fmt_ratio(highlights.get('win_rate'))} |",
        f"| Expectancy per trade | {_fmt_money(highlights.get('expectancy'))} |",
        f"| Profit factor | {_fmt_ratio(highlights.get('profit_factor'))} |",
        f"| Payoff ratio | {_fmt_ratio(highlights.get('payoff_ratio'))} |",
        f"| Max drawdown | {_fmt_money(highlights.get('max_drawdown'))} |",
        f"| Final equity | {_fmt_money(highlights.get('final_equity'))} |",
        f"| Peak equity | {_fmt_money(highlights.get('peak_equity'))} |",
        f"| Max drawdown % | {_fmt_pct(highlights.get('max_drawdown_pct'))} |",
        f"| Configured round-trip breakeven | {_fmt_pct(highlights.get('configured_round_trip_breakeven_pct'))} |",
        f"| Total intents | {highlights.get('total_intents', 0)} |",
        f"| Avg fee (bps) | {_fmt_ratio(highlights.get('avg_fee_bps'))} |",
        f"| Avg round-trip slippage (bps) | {_fmt_ratio(highlights.get('avg_round_trip_slippage_bps'))} |",
        f"| Losers reaching breakeven % | {_fmt_pct(highlights.get('losers_reached_breakeven_pct'))} |",
        "",
        "## Journal Summary",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Closed trades | {journal.get('closed_trades', 0)} |",
        f"| Wins | {expectancy.get('wins', 0)} |",
        f"| Losses | {expectancy.get('losses', 0)} |",
        f"| Avg win | {_fmt_money(expectancy.get('avg_win'))} |",
        f"| Avg loss | {_fmt_money(expectancy.get('avg_loss'))} |",
        f"| Expectancy | {_fmt_money(expectancy.get('expectancy'))} |",
        f"| Profit factor | {_fmt_ratio(journal.get('profit_factor'))} |",
        f"| Payoff ratio | {_fmt_ratio(journal.get('payoff_ratio'))} |",
        f"| Max drawdown | {_fmt_money(drawdown.get('max_drawdown'))} |",
        f"| Peak equity | {_fmt_money(drawdown.get('peak_equity'))} |",
        f"| Trough equity | {_fmt_money(drawdown.get('trough_equity'))} |",
        f"| Total fees | {_fmt_money(friction_summary.get('total_fees'))} |",
        f"| Total slippage | {_fmt_money(friction_summary.get('total_slippage'))} |",
        f"| Total friction | {_fmt_money(friction_summary.get('total_friction'))} |",
        f"| Avg friction per trade | {_fmt_money(friction_summary.get('avg_friction_per_trade'))} |",
        f"| Open positions | {journal.get('open_positions_count', 0)} |",
        "",
        "## Trade Breakdown (by Symbol)",
        "",
        "| Symbol | Trades | Wins | Losses | Win rate | Net PnL | Fees | Gross PnL | Avg PnL |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    if by_symbol:
        for symbol in sorted(by_symbol):
            group = by_symbol[symbol]
            lines.append(
                "| {symbol} | {trades} | {wins} | {losses} | {win_rate:.4f} | "
                "{net} | {fees} | {gross} | {avg} |".format(
                    symbol=symbol,
                    trades=group.get("trades", 0),
                    wins=group.get("wins", 0),
                    losses=group.get("losses", 0),
                    win_rate=float(group.get("win_rate") or 0.0),
                    net=_fmt_money(group.get("net_pnl")),
                    fees=_fmt_money(group.get("total_fees")),
                    gross=_fmt_money(group.get("gross_pnl")),
                    avg=_fmt_money(group.get("avg_pnl")),
                )
            )
    else:
        lines.append("| (none) | 0 | 0 | 0 | 0.0000 | 0.00 | 0.00 | 0.00 | 0.00 |")

    lines.extend(
        [
            "",
            "## Intent Audit",
            "",
            "| Status | Count |",
            "| :--- | ---: |",
        ]
    )
    if intent_by_status:
        for status in sorted(intent_by_status):
            lines.append(f"| {status} | {intent_by_status[status]} |")
    else:
        lines.append("| (none) | 0 |")
    lines.extend(
        [
            "",
            "### Top Rejection Reasons (FAILED / EXPIRED)",
            "",
            "| Reason | Count | % of rejected |",
            "| :--- | ---: | ---: |",
        ]
    )
    if rejection_reasons:
        for entry in rejection_reasons[:5]:
            lines.append(
                f"| {entry.get('reason', '')} | {entry.get('count', 0)} | "
                f"{_fmt_pct(entry.get('percentage'))} |"
            )
    else:
        lines.append("| (none) | 0 | n/a |")

    lines.extend(
        [
            "",
            "## Friction Breakeven",
            "",
            f"Configured round-trip breakeven: "
            f"**{_fmt_pct(friction_be.get('configured_round_trip_breakeven_pct'))}**",
            "",
            "| Scope | Trades | Avg fee % | Avg net PnL % | Avg gross PnL % |",
            "| :--- | ---: | ---: | ---: | ---: |",
            "| overall | {trades} | {fee} | {net} | {gross} |".format(
                trades=realized_overall.get("trades", 0),
                fee=_fmt_pct(realized_overall.get("avg_fee_pct")),
                net=_fmt_pct(realized_overall.get("avg_net_pnl_pct")),
                gross=_fmt_pct(realized_overall.get("avg_gross_pnl_pct")),
            ),
            "",
            "| Symbol | Timeframe | Bars | Avg ATR % | ATR/breakeven |",
            "| :--- | :--- | ---: | ---: | ---: |",
        ]
    )
    for symbol in sorted(volatility):
        for timeframe, entry in (volatility[symbol] or {}).items():
            lines.append(
                "| {symbol} | {tf} | {bars} | {atr_pct} | {ratio} |".format(
                    symbol=symbol,
                    tf=timeframe,
                    bars=entry.get("bars", 0),
                    atr_pct=_fmt_pct(entry.get("avg_atr_pct")),
                    ratio=_fmt_ratio(entry.get("atr_to_breakeven_ratio")),
                )
            )

    lines.extend(
        [
            "",
            "## Trade Excursion (MFE/MAE)",
            "",
            "| Closed | Covered | Uncovered | Avg MFE % | Avg MAE % | Losers reached BE | Losers reached BE % |",
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            "| {closed} | {covered} | {uncovered} | {mfe} | {mae} | {reached} | {pct} |".format(
                closed=excursion_overall.get("closed_trades", 0),
                covered=excursion_overall.get("covered_trades", 0),
                uncovered=excursion_overall.get("uncovered_trades", 0),
                mfe=_fmt_pct(excursion_overall.get("avg_mfe_pct")),
                mae=_fmt_pct(excursion_overall.get("avg_mae_pct")),
                reached=excursion_overall.get("losers_reached_breakeven_count", 0),
                pct=_fmt_pct(excursion_overall.get("losers_reached_breakeven_pct")),
            ),
            "",
            "## Regime Audit",
            "",
            "| Bucket | Trades | Net PnL | Avg PnL | Avg entry ATR % |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    for label, groups in (("session", by_session), ("regime", by_regime)):
        for name in sorted(groups):
            bucket = groups[name]
            lines.append(
                "| {label}:{name} | {trades} | {net} | {avg} | {atr} |".format(
                    label=label,
                    name=name,
                    trades=bucket.get("trades", 0),
                    net=_fmt_money(bucket.get("net_pnl")),
                    avg=_fmt_money(bucket.get("avg_pnl")),
                    atr=_fmt_pct(bucket.get("avg_entry_atr_pct")),
                )
            )

    lines.extend(
        [
            "",
            "## Execution Quality",
            "",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Avg fee (bps) | {_fmt_ratio(fee_overall.get('avg_entry_exit_fee_bps'))} |",
            f"| Matched entries | {slippage.get('matched_entries', 0)} |",
            f"| Avg entry slippage (bps) | {_fmt_ratio(slippage.get('avg_entry_slippage_bps'))} |",
            f"| Matched exits | {slippage.get('matched_exits', 0)} |",
            f"| Avg exit slippage (bps) | {_fmt_ratio(slippage.get('avg_exit_slippage_bps'))} |",
            f"| Avg round-trip slippage (bps) | {_fmt_ratio(slippage.get('avg_round_trip_slippage_bps'))} |",
            "",
            "| Exit reason | Trades | Avg PnL | Avg fee |",
            "| :--- | ---: | ---: | ---: |",
        ]
    )
    if exit_quality:
        for reason in sorted(exit_quality):
            bucket = exit_quality[reason]
            lines.append(
                "| {reason} | {trades} | {pnl} | {fee} |".format(
                    reason=reason,
                    trades=bucket.get("trades", 0),
                    pnl=_fmt_money(bucket.get("avg_pnl")),
                    fee=_fmt_money(bucket.get("avg_fee")),
                )
            )
    else:
        lines.append("| (none) | 0 | n/a | n/a |")

    lines.extend(
        [
            "",
            "## Equity Curve & Drawdowns",
            "",
            f"Final equity: {_fmt_money(equity_summary.get('final_equity'))}"
            f" | Peak equity: {_fmt_money(equity_summary.get('peak_equity'))}"
            f" | Max drawdown: {_fmt_money(equity_summary.get('max_drawdown_abs'))}"
            f" ({_fmt_pct(equity_summary.get('max_drawdown_pct'))})",
            "",
            "| Peak | Trough | Drawdown | Start | Recovery | Trades | Recovered |",
            "| ---: | ---: | ---: | :--- | :--- | ---: | :--- |",
        ]
    )
    if episodes:
        for episode in episodes:
            lines.append(
                "| {peak} | {trough} | {dd} | {start} | {recovery} | {trades} | {recovered} |".format(
                    peak=_fmt_money(episode.get("peak_equity")),
                    trough=_fmt_money(episode.get("trough_equity")),
                    dd=_fmt_money(episode.get("drawdown_abs")),
                    start=episode.get("start_time"),
                    recovery=episode.get("recovery_time"),
                    trades=episode.get("trades_in_episode", 0),
                    recovered="yes" if episode.get("recovered") else "no",
                )
            )
    else:
        lines.append("| n/a | n/a | 0.00 |  |  | 0 | no |")

    lines.extend(
        [
            "",
            "| Bucket | Trades | Win rate | Net PnL | Fees | Gross PnL |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for key in ("prior_trades", "recent_window"):
        bucket = rolling.get(key) or {}
        lines.append(
            "| {key} | {trades} | {win_rate:.4f} | {net} | {fees} | {gross} |".format(
                key=key,
                trades=bucket.get("trades", 0),
                win_rate=float(bucket.get("win_rate") or 0.0),
                net=_fmt_money(bucket.get("net_pnl")),
                fees=_fmt_money(bucket.get("total_fees")),
                gross=_fmt_money(bucket.get("gross_pnl")),
            )
        )
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.soak_diagnostics",
        description=(
            "Unified, strictly read-only soak diagnostics composed "
            "from the existing ATLAS analysis modules."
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
            "Optional ISO-8601 since filter forwarded to each "
            "section that accepts one, e.g. 2026-12-15T16:50:00+00:00."
        ),
    )
    parser.add_argument(
        "--initial-equity",
        type=float,
        default=10_000.0,
        help="Starting equity for drawdown/equity sections (default: 10000).",
    )
    parser.add_argument(
        "--window",
        type=int,
        default=10,
        help="Rolling recent-trades window for the equity curve (default: 10).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print deterministic JSON instead of the Markdown report.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns a process exit code."""
    args = _build_parser().parse_args(argv)
    payload = build_soak_diagnostics_from_db(
        db_path=args.db,
        since_exit_time=args.since,
        initial_equity=args.initial_equity,
        rolling_window=args.window,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_soak_diagnostics_markdown(payload, db_path=args.db), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
