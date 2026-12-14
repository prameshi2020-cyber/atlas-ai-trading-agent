"""
Advisory-only trade journal analytics for ATLAS.

Architecture guarantees:
- Strictly advisory and read-only: NEVER imports ``app.trading``,
  ``app.risk``, or ``app.strategy``, never issues orders, and never reads or
  writes ``.db`` / ``.sqlite`` / ``.sqlite3`` / ``atlas.db`` paths.
- Offline & deterministic: closed trades are loaded from local ``.csv`` /
  ``.json`` exports only; every metric is computed in-memory with no network
  or database access.
- Fail-closed: refuses empty trade sets, non-positive initial capital, and
  any database-suffixed input or output path.
- Strict JSON serialization (``allow_nan=False`` compatible): profit factor
  is represented as ``None`` when gross loss is zero instead of ``inf``.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

import pandas as pd

FORBIDDEN_DB_SUFFIXES: tuple[str, ...] = (".db", ".sqlite", ".sqlite3")
FORBIDDEN_DB_NAMES: frozenset[str] = frozenset({"atlas.db"})

_REQUIRED_COLUMNS: tuple[str, ...] = (
    "symbol",
    "side",
    "quantity",
    "entry_price",
    "exit_price",
    "pnl",
)
_OPTIONAL_COLUMNS: tuple[str, ...] = (
    "fee",
    "entry_time",
    "exit_time",
    "exit_reason",
    "status",
)


def _reject_db_path(path: Path, *, label: str) -> None:
    if (
        path.suffix.lower() in FORBIDDEN_DB_SUFFIXES
        or path.name.lower() in FORBIDDEN_DB_NAMES
    ):
        raise ValueError(f"refusing to use database path as {label}: {path}")


@dataclass(frozen=True, slots=True)
class TradeRecord:
    """Normalized closed-trade record."""

    symbol: str
    side: str
    quantity: float
    entry_price: float
    exit_price: float
    pnl: float
    fee: float
    entry_time: str | None
    exit_time: str | None
    exit_reason: str
    status: str


@dataclass(frozen=True, slots=True)
class GroupBreakdown:
    """Aggregated performance for one grouping key (symbol or exit reason)."""

    key: str
    trade_count: int
    win_count: int
    loss_count: int
    net_pnl: float
    total_fees: float
    win_rate_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "trade_count": self.trade_count,
            "win_count": self.win_count,
            "loss_count": self.loss_count,
            "net_pnl": round(self.net_pnl, 4),
            "total_fees": round(self.total_fees, 4),
            "win_rate_pct": round(self.win_rate_pct, 2),
        }


@dataclass(frozen=True, slots=True)
class TradePerformanceSummary:
    """Deterministic headline metrics over the closed-trade journal."""

    total_closed_trades: int
    win_count: int
    loss_count: int
    breakeven_count: int
    win_rate_pct: float
    gross_profit: float
    gross_loss: float
    net_pnl: float
    total_fees: float
    profit_factor: float | None
    expectancy_per_trade: float
    max_consecutive_losses: int
    initial_capital: float
    peak_equity: float
    trough_equity: float
    final_equity: float
    max_drawdown_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_closed_trades": self.total_closed_trades,
            "win_count": self.win_count,
            "loss_count": self.loss_count,
            "breakeven_count": self.breakeven_count,
            "win_rate_pct": round(self.win_rate_pct, 2),
            "gross_profit": round(self.gross_profit, 4),
            "gross_loss": round(self.gross_loss, 4),
            "net_pnl": round(self.net_pnl, 4),
            "total_fees": round(self.total_fees, 4),
            "profit_factor": (
                round(self.profit_factor, 4) if self.profit_factor is not None else None
            ),
            "expectancy_per_trade": round(self.expectancy_per_trade, 4),
            "max_consecutive_losses": self.max_consecutive_losses,
            "initial_capital": round(self.initial_capital, 2),
            "peak_equity": round(self.peak_equity, 4),
            "trough_equity": round(self.trough_equity, 4),
            "final_equity": round(self.final_equity, 4),
            "max_drawdown_pct": round(self.max_drawdown_pct, 4),
        }


@dataclass(frozen=True, slots=True)
class JournalAnalyticsReport:
    """Complete offline trade-journal analytics report."""

    generated_at: datetime
    source_file: str
    summary: TradePerformanceSummary
    by_symbol: tuple[GroupBreakdown, ...]
    by_exit_reason: tuple[GroupBreakdown, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "advisory_only": True,
            "generated_at": self.generated_at.isoformat(),
            "source_file": self.source_file,
            "summary": self.summary.to_dict(),
            "by_symbol": [b.to_dict() for b in self.by_symbol],
            "by_exit_reason": [b.to_dict() for b in self.by_exit_reason],
        }

    def format_markdown(self) -> str:
        s = self.summary
        pf = (
            f"{s.profit_factor:.3f}"
            if s.profit_factor is not None
            else "n/a (no losses)"
        )
        lines = [
            "# ATLAS Trade Journal Analytics",
            f"Generated at: `{self.generated_at.isoformat()}` | Source: `{self.source_file}`",
            "",
            "## Headline Metrics",
            "| Metric | Value |",
            "| :--- | ---: |",
            f"| Total closed trades | {s.total_closed_trades} |",
            f"| Wins / Losses / Breakeven | {s.win_count} / {s.loss_count} / {s.breakeven_count} |",
            f"| Win rate | {s.win_rate_pct:.2f}% |",
            f"| Gross profit | {s.gross_profit:+,.2f} |",
            f"| Gross loss | -{s.gross_loss:,.2f} |",
            f"| Net PnL | {s.net_pnl:+,.2f} |",
            f"| Total fees | {s.total_fees:,.2f} |",
            f"| Profit factor | {pf} |",
            f"| Expectancy per trade | {s.expectancy_per_trade:+,.4f} |",
            f"| Max consecutive losses | {s.max_consecutive_losses} |",
            f"| Equity (initial -> final) | {s.initial_capital:,.2f} -> {s.final_equity:,.2f} |",
            f"| Peak / trough equity | {s.peak_equity:,.2f} / {s.trough_equity:,.2f} |",
            f"| Max drawdown | {s.max_drawdown_pct:.2f}% |",
            "",
            "## By Symbol",
            "| Symbol | Trades | Wins | Losses | Net PnL | Fees | Win % |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for b in self.by_symbol:
            lines.append(
                f"| {b.key} | {b.trade_count} | {b.win_count} | {b.loss_count} | "
                f"{b.net_pnl:+,.2f} | {b.total_fees:,.2f} | {b.win_rate_pct:.2f}% |"
            )
        lines.extend(
            [
                "",
                "## By Exit Reason",
                "| Exit Reason | Trades | Wins | Losses | Net PnL | Fees | Win % |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for b in self.by_exit_reason:
            lines.append(
                f"| {b.key} | {b.trade_count} | {b.win_count} | {b.loss_count} | "
                f"{b.net_pnl:+,.2f} | {b.total_fees:,.2f} | {b.win_rate_pct:.2f}% |"
            )
        lines.extend(
            [
                "",
                "> **Advisory Notice:** strictly analytical and read-only. "
                "No orders are issued and no risk limits are altered.",
            ]
        )
        return "\n".join(lines)


def _load_trade_records(path: str | Path) -> tuple[list[dict[str, Any]], str]:
    """Load and minimally validate a local .csv/.json trade export (fail-closed)."""
    raw = str(path).strip()
    if not raw:
        raise ValueError("trades file path cannot be empty")
    resolved = Path(raw)
    _reject_db_path(resolved, label="trades input")
    if resolved.suffix.lower() not in (".csv", ".json"):
        raise ValueError(
            f"unsupported trades file extension {resolved.suffix!r}; expected .csv or .json"
        )
    if not resolved.exists():
        raise FileNotFoundError(f"trades file not found: {resolved}")
    if not resolved.is_file():
        raise ValueError(f"trades path is not a regular file: {resolved}")

    if resolved.suffix.lower() == ".csv":
        try:
            df = pd.read_csv(resolved)
        except Exception as exc:  # noqa: BLE001 - surface a friendly error
            raise ValueError(f"{resolved}: failed to parse CSV ({exc})") from exc
        records = df.to_dict(orient="records")
    else:
        try:
            payload = json.loads(resolved.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{resolved}: invalid JSON syntax ({exc})") from exc
        if isinstance(payload, list):
            records = payload
        elif isinstance(payload, dict) and isinstance(payload.get("trades"), list):
            records = payload["trades"]
        else:
            raise ValueError(
                f"{resolved}: JSON trades root must be a list or a dict containing 'trades'"
            )
        if not all(isinstance(r, dict) for r in records):
            raise ValueError(f"{resolved}: every trade entry must be an object/dict")

    return records, resolved.name


def _normalize_records(
    records: Sequence[dict[str, Any]], *, source_label: str
) -> list[TradeRecord]:
    normalized: list[TradeRecord] = []
    for idx, row in enumerate(records):
        missing = [c for c in _REQUIRED_COLUMNS if row.get(c) is None]
        if missing:
            raise ValueError(
                f"{source_label}: trade [{idx}] missing required fields {missing}"
            )

        def num(field: str) -> float:
            try:
                value = float(row[field])
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"{source_label}: trade [{idx}] field {field!r} is not numeric"
                ) from exc
            if not math.isfinite(value):
                raise ValueError(
                    f"{source_label}: trade [{idx}] field {field!r} is non-finite"
                )
            return value

        symbol = str(row["symbol"]).strip().upper()
        side = str(row["side"]).strip().upper()
        if not symbol or not side:
            raise ValueError(f"{source_label}: trade [{idx}] has empty symbol or side")

        quantity = num("quantity")
        entry_price = num("entry_price")
        exit_price = num("exit_price")
        pnl = num("pnl")
        if quantity <= 0.0:
            raise ValueError(f"{source_label}: trade [{idx}] quantity must be positive")
        if entry_price <= 0.0 or exit_price <= 0.0:
            raise ValueError(f"{source_label}: trade [{idx}] prices must be positive")

        fee_raw = row.get("fee")
        fee = (
            float(fee_raw)
            if fee_raw is not None and str(fee_raw).strip() != ""
            else 0.0
        )
        if not math.isfinite(fee):
            raise ValueError(f"{source_label}: trade [{idx}] fee is non-finite")

        entry_time = row.get("entry_time")
        exit_time = row.get("exit_time")
        normalized.append(
            TradeRecord(
                symbol=symbol,
                side=side,
                quantity=quantity,
                entry_price=entry_price,
                exit_price=exit_price,
                pnl=pnl,
                fee=fee,
                entry_time=str(entry_time).strip()
                if entry_time not in (None, "")
                else None,
                exit_time=str(exit_time).strip()
                if exit_time not in (None, "")
                else None,
                exit_reason=str(row.get("exit_reason", "unspecified")).strip()
                or "unspecified",
                status=str(row.get("status", "closed")).strip() or "closed",
            )
        )
    return normalized


def _breakdown(
    records: Sequence[TradeRecord], key_fn: Any
) -> tuple[GroupBreakdown, ...]:
    grouped: dict[str, list[TradeRecord]] = {}
    for rec in records:
        grouped.setdefault(key_fn(rec), []).append(rec)

    rows: list[GroupBreakdown] = []
    for key in sorted(grouped):
        group = grouped[key]
        wins = sum(1 for r in group if r.pnl > 0.0)
        losses = sum(1 for r in group if r.pnl < 0.0)
        net = sum(r.pnl for r in group)
        fees = sum(r.fee for r in group)
        rows.append(
            GroupBreakdown(
                key=key,
                trade_count=len(group),
                win_count=wins,
                loss_count=losses,
                net_pnl=net,
                total_fees=fees,
                win_rate_pct=(wins / len(group)) * 100.0,
            )
        )
    return tuple(rows)


def build_journal_analytics_report(
    trades_records: Sequence[dict[str, Any]],
    *,
    initial_capital: float = 10_000.0,
    source_file: str = "inline",
    generated_at: datetime | None = None,
) -> JournalAnalyticsReport:
    """Compute deterministic closed-trade analytics from normalized records."""
    if isinstance(trades_records, (str, bytes)) or not isinstance(
        trades_records, Sequence
    ):
        raise TypeError("trades_records must be a sequence of trade dicts")

    if (
        isinstance(initial_capital, bool)
        or not isinstance(initial_capital, (int, float))
        or not math.isfinite(float(initial_capital))
        or float(initial_capital) <= 0.0
    ):
        raise ValueError("initial_capital must be a finite positive number")

    now = generated_at or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("generated_at must be a timezone-aware datetime")

    records = _normalize_records(list(trades_records), source_label=source_file)
    if not records:
        raise ValueError("trades file contains zero closed trades")

    wins = sum(1 for r in records if r.pnl > 0.0)
    losses = sum(1 for r in records if r.pnl < 0.0)
    breakeven = sum(1 for r in records if r.pnl == 0.0)

    gross_profit = sum(r.pnl for r in records if r.pnl > 0.0)
    gross_loss = abs(sum(r.pnl for r in records if r.pnl < 0.0))
    fees = sum(r.fee for r in records)
    net = sum(r.pnl for r in records)

    profit_factor = gross_profit / gross_loss if gross_loss > 0.0 else None

    consecutive = 0
    max_consecutive = 0
    for r in records:
        if r.pnl < 0.0:
            consecutive += 1
            max_consecutive = max(max_consecutive, consecutive)
        else:
            consecutive = 0

    equity = float(initial_capital)
    peak = equity
    trough = equity
    max_dd_pct = 0.0
    for r in records:
        equity += r.pnl
        peak = max(peak, equity)
        trough = min(trough, equity)
        if peak > 0.0:
            max_dd_pct = max(max_dd_pct, ((peak - equity) / peak) * 100.0)

    summary = TradePerformanceSummary(
        total_closed_trades=len(records),
        win_count=wins,
        loss_count=losses,
        breakeven_count=breakeven,
        win_rate_pct=(wins / len(records)) * 100.0,
        gross_profit=gross_profit,
        gross_loss=gross_loss,
        net_pnl=net,
        total_fees=fees,
        profit_factor=profit_factor,
        expectancy_per_trade=net / len(records),
        max_consecutive_losses=max_consecutive,
        initial_capital=float(initial_capital),
        peak_equity=peak,
        trough_equity=trough,
        final_equity=equity,
        max_drawdown_pct=max_dd_pct,
    )

    return JournalAnalyticsReport(
        generated_at=now,
        source_file=source_file,
        summary=summary,
        by_symbol=_breakdown(records, lambda r: r.symbol),
        by_exit_reason=_breakdown(records, lambda r: r.exit_reason),
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Read-only advisory CLI: trade journal analytics from local CSV/JSON."""
    parser = argparse.ArgumentParser(
        prog="python -m app.analysis.journal_analytics",
        description="ATLAS read-only trade journal analytics CLI.",
    )
    parser.add_argument(
        "--trades-file",
        required=True,
        help="Local .csv or .json closed-trade export; database extensions refused.",
    )
    parser.add_argument(
        "--initial-capital",
        type=float,
        default=10_000.0,
        help="Starting equity used for drawdown computation (default: 10000.0).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output file path (.md or .json); refuses database paths.",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)

    records, source_name = _load_trade_records(args.trades_file)
    report = build_journal_analytics_report(
        records,
        initial_capital=args.initial_capital,
        source_file=source_name,
    )

    rendered = (
        json.dumps(report.to_dict(), indent=2, allow_nan=False)
        if args.format == "json"
        else report.format_markdown()
    )

    if args.output:
        out_path = Path(args.output)
        _reject_db_path(out_path, label="output")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))


import math
from typing import Iterable


def _validate_finite_floats(values: Iterable[float], *, allow_negative: bool, name: str) -> list[float]:
    result: list[float] = []
    for val in values:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValueError(f"{name} entries must be finite numbers")
        fval = float(val)
        if not allow_negative and fval < 0.0:
            raise ValueError(f"{name} entries cannot be negative")
        result.append(fval)
    return result


def compute_trade_expectancy(pnls: Iterable[float]) -> dict[str, float | int]:
    """Compute trade expectancy and win/loss averages from closed trade PnLs."""
    vals = _validate_finite_floats(pnls, allow_negative=True, name="pnls")
    total = len(vals)
    if total == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": 0.0,
            "avg_win": 0.0,
            "avg_loss": 0.0,
            "expectancy": 0.0,
        }

    wins = [x for x in vals if x > 0.0]
    losses = [abs(x) for x in vals if x < 0.0]
    win_count = len(wins)
    loss_count = len(losses)

    win_rate = win_count / total
    loss_rate = loss_count / total
    avg_win = (sum(wins) / win_count) if win_count > 0 else 0.0
    avg_loss = (sum(losses) / loss_count) if loss_count > 0 else 0.0
    expectancy = (win_rate * avg_win) - (loss_rate * avg_loss)

    return {
        "trades": total,
        "wins": win_count,
        "losses": loss_count,
        "win_rate": win_rate,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "expectancy": expectancy,
    }


def compute_friction_ratio(
    *,
    fees: Iterable[float],
    slippage_costs: Iterable[float],
    gross_pnls: Iterable[float],
) -> float:
    """Compute total friction cost divided by total absolute gross PnL."""
    fee_vals = _validate_finite_floats(fees, allow_negative=False, name="fees")
    slip_vals = _validate_finite_floats(slippage_costs, allow_negative=False, name="slippage_costs")
    gross_vals = _validate_finite_floats(gross_pnls, allow_negative=True, name="gross_pnls")

    total_friction = sum(fee_vals) + sum(slip_vals)
    total_abs_gross = sum(abs(g) for g in gross_vals)

    if total_abs_gross == 0.0:
        return 0.0

    ratio = total_friction / total_abs_gross
    if not math.isfinite(ratio):
        raise ValueError("friction ratio must be finite")
    return ratio
