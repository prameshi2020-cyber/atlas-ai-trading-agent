"""
Phase 4 P1: Read-only operator health and portfolio reporting.

``build_operator_health_report`` produces a diagnostic snapshot of the
paper-trading stack WITHOUT mutating anything: no broker cash/positions,
no risk-manager state, no position records, no database rows. Every
input that cannot be validated is surfaced as a human-readable issue and
the affected aggregates are left ``None`` (fail closed for reporting),
so operators always receive a report instead of an exception.

The only writes permitted are self-initialising ``CREATE TABLE IF NOT
EXISTS`` calls (trade journal / pending intents) so safe read queries
work on a fresh database.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.analysis.analytics import AnalyticsEngine
from app.risk.models import RiskConfig
from app.trading.execution import ExecutionEngine, verify_holdings_consistency
from app.trading.intent_manager import load_pending_intents
from app.trading.journal import initialize_trade_journal
from app.trading.price_provider import PortfolioEquityError
from app.trading.bootstrap import create_paper_trading_engine
from app.trading.price_provider import DatabaseMarkPriceProvider
from app.database.models import (
    initialize_candle_database,
    initialize_database,
    initialize_pending_intents_database,
    initialize_position_database,
)


@dataclass(frozen=True, slots=True)
class PositionSnapshot:
    symbol: str
    side: str
    quantity: float
    entry_price: float
    stop_price: float | None
    trade_id: str | None
    mark_price: float | None
    unrealized_pnl: float | None
    mark_age_seconds: float | None


@dataclass(frozen=True, slots=True)
class OperatorHealthReport:
    timestamp: datetime
    healthy: bool
    issues: list[str]
    cash: float
    spendable_cash: float | None
    portfolio_equity: float | None
    unrealized_pnl: float | None
    equity_peak: float
    current_drawdown_pct: float | None
    day_start_equity: float
    realized_daily_pnl: float
    daily_pnl_pct: float
    halted: bool
    halt_reason: str | None
    open_position_count: int
    max_concurrent_positions: int
    positions: list[PositionSnapshot]
    pending_intents_count: int
    executing_intents_count: int
    performance: Any | None = None
    market_data: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """
        JSON-friendly serialization: datetimes via ``isoformat()`` and
        nested dataclasses via ``dataclasses.asdict``-style flattening.
        """
        positions = []

        for position in self.positions:
            entry: dict[str, Any] = {
                "symbol": position.symbol,
                "side": position.side,
                "quantity": position.quantity,
                "entry_price": position.entry_price,
                "stop_price": position.stop_price,
                "trade_id": position.trade_id,
                "mark_price": position.mark_price,
                "unrealized_pnl": position.unrealized_pnl,
                "mark_age_seconds": position.mark_age_seconds,
            }
            positions.append(entry)

        performance: dict[str, Any] | None = None

        if self.performance is not None:
            performance = {
                "total_trades": self.performance.total_trades,
                "winning_trades": self.performance.winning_trades,
                "losing_trades": self.performance.losing_trades,
                "win_rate_pct": _json_safe(self.performance.win_rate_pct),
                "gross_profit": _json_safe(self.performance.gross_profit),
                "gross_loss": _json_safe(self.performance.gross_loss),
                "net_pnl": _json_safe(self.performance.net_pnl),
                "profit_factor": _json_safe_profit_factor(
                    self.performance.profit_factor,
                ),
                "expectancy": _json_safe(self.performance.expectancy),
                "total_fees": _json_safe(self.performance.total_fees),
            }

        return {
            "timestamp": self.timestamp.isoformat(),
            "healthy": self.healthy,
            "issues": list(self.issues),
            "cash": self.cash,
            "spendable_cash": self.spendable_cash,
            "portfolio_equity": self.portfolio_equity,
            "unrealized_pnl": self.unrealized_pnl,
            "equity_peak": self.equity_peak,
            "current_drawdown_pct": self.current_drawdown_pct,
            "day_start_equity": self.day_start_equity,
            "realized_daily_pnl": self.realized_daily_pnl,
            "daily_pnl_pct": self.daily_pnl_pct,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "open_position_count": self.open_position_count,
            "max_concurrent_positions": self.max_concurrent_positions,
            "positions": positions,
            "pending_intents_count": self.pending_intents_count,
            "executing_intents_count": self.executing_intents_count,
            "performance": performance,
            "market_data": self.market_data,
        }

    def format_summary(self) -> str:
        """
        Multi-line human-readable operator status summary.
        """
        lines: list[str] = []

        status = "HEALTHY" if self.healthy else "UNHEALTHY"
        lines.append(f"Operator status: {status}")
        lines.append(f"As of: {self.timestamp.isoformat()}")

        if self.issues:
            lines.append("Issues:")
            for issue in self.issues:
                lines.append(f"  - {issue}")

        lines.append(
            f"Cash: {self.cash:.2f}"
            f" | spendable: "
            + (
                f"{self.spendable_cash:.2f}"
                if self.spendable_cash is not None
                else "unavailable"
            )
            + " | equity: "
            + (
                f"{self.portfolio_equity:.2f}"
                if self.portfolio_equity is not None
                else "unavailable"
            )
        )

        if self.portfolio_equity is not None:
            lines.append(
                f"Unrealized PnL: "
                + (
                    f"{self.unrealized_pnl:.2f}"
                    if self.unrealized_pnl is not None
                    else "unavailable"
                )
                + f" | drawdown: "
                + (
                    f"{self.current_drawdown_pct:.2f}%"
                    if self.current_drawdown_pct is not None
                    else "unavailable"
                )
            )

        lines.append(
            f"Equity peak: {self.equity_peak:.2f}"
            f" | day start: {self.day_start_equity:.2f}"
            f" | realized daily PnL: {self.realized_daily_pnl:.2f}"
            f" ({self.daily_pnl_pct:.2f}%)"
        )

        lines.append(
            f"Risk: halted={self.halted}"
            + (f" reason={self.halt_reason!r}" if self.halt_reason else "")
            + f" | positions: {self.open_position_count}"
            f"/{self.max_concurrent_positions}"
        )

        for position in self.positions:
            mark = (
                f"{position.mark_price:.2f}"
                if position.mark_price is not None
                else "no mark"
            )
            pnl = (
                f"{position.unrealized_pnl:.2f}"
                if position.unrealized_pnl is not None
                else "n/a"
            )
            lines.append(
                f"  {position.symbol} {position.side} "
                f"qty={position.quantity:.4f} "
                f"entry={position.entry_price:.2f} mark={mark} "
                f"uPnL={pnl} stop={position.stop_price} "
                f"trade={position.trade_id}"
            )

        lines.append(
            f"Intents: pending={self.pending_intents_count}"
            f" executing={self.executing_intents_count}"
        )

        if self.performance is not None:
            lines.append(
                f"Performance: trades={self.performance.total_trades}"
                f" win_rate={self.performance.win_rate_pct:.1f}%"
                f" net_pnl={self.performance.net_pnl:.2f}"
            )

        if self.market_data is not None:
            lines.append(
                "Market data: "
                f"status={self.market_data.get('status', 'UNKNOWN')} "
                f"timeframe={self.market_data.get('timeframe', 'n/a')}"
            )
            for feed_name in ("tickers", "candles"):
                feed = self.market_data.get(feed_name)
                if isinstance(feed, dict):
                    lines.append(
                        f"  {feed_name}: status={feed.get('status', 'UNKNOWN')} "
                        f"saved={len(feed.get('saved_symbols', []))}/"
                        f"{len(feed.get('requested_symbols', []))} "
                        f"missing={feed.get('missing_symbols', [])}"
                    )

        return "\n".join(lines)


def _json_safe(value: Any) -> Any:
    """
    Convert a scalar so ``json.dumps(..., allow_nan=False)`` never fails:
    non-finite floats become ``None``; everything else passes through.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return None

    return value


def _json_safe_profit_factor(value: Any) -> Any:
    """
    Profit factor is unbounded above by contract (no losing trades), so a
    positive infinity is serialized as the string ``"inf"`` while other
    non-finite values (NaN, -inf) fail closed to ``None``.
    """
    if isinstance(value, float) and math.isinf(value):
        return "inf" if value > 0 else None

    return _json_safe(value)


def _validate_quote(
    quote,
    *,
    symbol: str,
    evaluation_time: datetime,
    eval_utc: datetime,
    max_mark_age,
    issues: list[str],
) -> tuple[float | None, float | None]:
    """
    Validate a mark quote for a symbol. Returns ``(price, age_seconds)``
    or ``(None, None)`` when the quote is unusable.
    """
    if quote is None:
        issues.append(f"no mark quote available for {symbol}")
        return None, None

    price = quote.price

    if (
        isinstance(price, bool)
        or not isinstance(price, (int, float))
        or not math.isfinite(float(price))
        or float(price) <= 0
    ):
        issues.append(f"invalid mark price for {symbol}: {price!r}")
        return None, None

    quote_time = quote.timestamp

    if (
        not isinstance(quote_time, datetime)
        or quote_time.tzinfo is None
        or quote_time.utcoffset() is None
    ):
        issues.append(f"mark quote timestamp for {symbol} is naive")
        return None, None

    quote_utc = quote_time.astimezone(timezone.utc)

    if quote_utc > eval_utc:
        issues.append(f"mark quote for {symbol} is in the future")
        return None, None

    age_seconds = (eval_utc - quote_utc).total_seconds()

    if max_mark_age is not None and age_seconds > max_mark_age.total_seconds():
        issues.append(
            f"stale mark quote for {symbol}: "
            f"age={age_seconds:.0f}s exceeds limit="
            f"{max_mark_age.total_seconds():.0f}s"
        )
        return None, None

    return float(price), age_seconds


def build_operator_health_report(
    engine: ExecutionEngine,
    *,
    evaluation_time: datetime | None = None,
    include_journal: bool = True,
    market_collection_report: Any | None = None,
) -> OperatorHealthReport:
    """
    Read-only diagnostic snapshot of the trading stack. Never raises for
    unhealthy state: problems are recorded in ``issues`` and affected
    aggregates fail closed to ``None``.
    """
    if evaluation_time is None:
        evaluation_time = datetime.now(timezone.utc)

    if (
        not isinstance(evaluation_time, datetime)
        or evaluation_time.tzinfo is None
        or evaluation_time.utcoffset() is None
    ):
        raise ValueError("evaluation_time must be timezone-aware")

    eval_utc = evaluation_time.astimezone(timezone.utc)
    issues: list[str] = []

    # ---- holdings consistency (read-only cross-check) -----------------
    try:
        verify_holdings_consistency(
            engine.broker,
            engine.position_manager,
        )
    except PortfolioEquityError as exc:
        issues.append(str(exc))

    risk_state = engine.risk_manager.state
    config = engine.risk_manager.config

    cash = engine.broker.cash
    cash_finite = (
        not isinstance(cash, bool)
        and isinstance(cash, (int, float))
        and math.isfinite(float(cash))
    )
    cash_value = float(cash) if cash_finite else 0.0

    positions = sorted(
        engine.position_manager.all_positions(),
        key=lambda position: position.symbol,
    )

    open_position_count = len(positions)

    # ---- per-position valuation --------------------------------------
    mark_prices: dict[str, float] = {}
    snapshots: list[PositionSnapshot] = []
    unrealized_total = 0.0
    all_quotes_valid = True

    for position in positions:
        mark_price: float | None = None
        unrealized: float | None = None
        mark_age: float | None = None

        if engine.mark_price_provider is None:
            issues.append(f"no mark price provider configured for {position.symbol}")
            all_quotes_valid = False
        else:
            quote = engine.mark_price_provider.get_mark_quote(
                position.symbol,
                evaluation_time=evaluation_time,
            )

            price, age = _validate_quote(
                quote,
                symbol=position.symbol,
                evaluation_time=evaluation_time,
                eval_utc=eval_utc,
                max_mark_age=engine.max_mark_age,
                issues=issues,
            )

            if price is not None:
                mark_prices[position.symbol] = price
                mark_price = price
                mark_age = age

                if position.side == "LONG":
                    unrealized = (price - position.entry_price) * position.quantity
                else:
                    unrealized = (position.entry_price - price) * position.quantity

                unrealized_total += unrealized
            else:
                all_quotes_valid = False

        snapshots.append(
            PositionSnapshot(
                symbol=position.symbol,
                side=position.side,
                quantity=position.quantity,
                entry_price=position.entry_price,
                stop_price=position.stop_price,
                trade_id=position.trade_id,
                mark_price=mark_price,
                unrealized_pnl=unrealized,
                mark_age_seconds=mark_age,
            )
        )

    # ---- aggregate valuation (fail closed) ----------------------------
    portfolio_equity: float | None = None
    spendable_cash: float | None = None
    unrealized_pnl: float | None = None

    if positions:
        if all_quotes_valid:
            try:
                portfolio_equity = engine.broker.portfolio_equity(
                    mark_prices=mark_prices,
                )
                spendable_cash = engine.broker.spendable_cash(
                    mark_prices=mark_prices,
                )
                unrealized_pnl = unrealized_total
            except PortfolioEquityError as exc:
                issues.append(f"portfolio valuation failed: {exc}")
                portfolio_equity = None
                spendable_cash = None
                unrealized_pnl = None
        else:
            issues.append(
                "portfolio equity unavailable: not all open positions "
                "have valid mark quotes"
            )
    else:
        if cash_finite and cash_value > 0:
            portfolio_equity = cash_value
            spendable_cash = max(0.0, cash_value)
            unrealized_pnl = 0.0
        else:
            issues.append("account cash is non-positive or non-finite")
            portfolio_equity = cash_value if cash_finite else None
            spendable_cash = 0.0
            unrealized_pnl = 0.0

    # ---- risk aggregates ----------------------------------------------
    current_drawdown_pct: float | None = None

    if (
        portfolio_equity is not None
        and risk_state.equity_peak > 0
        and isinstance(risk_state.equity_peak, (int, float))
        and not isinstance(risk_state.equity_peak, bool)
    ):
        current_drawdown_pct = (
            max(
                0.0,
                (risk_state.equity_peak - portfolio_equity) / risk_state.equity_peak,
            )
            * 100.0
        )

    daily_pnl_pct = (
        (risk_state.realized_daily_pnl / risk_state.day_start_equity) * 100.0
        if risk_state.day_start_equity > 0
        else 0.0
    )

    if risk_state.halted:
        issues.append(f"risk manager halted: {risk_state.halt_reason}")

    market_data = None
    if market_collection_report is not None:
        market_data = market_collection_report.to_dict()
        if not market_collection_report.healthy:
            issues.append(
                "market data collection incomplete: "
                + market_collection_report.format_summary()
            )

    # ---- deferred intents (read-only) ---------------------------------
    pending = load_pending_intents(status="PENDING")
    executing = load_pending_intents(status="EXECUTING")

    if len(executing) > 0:
        issues.append(f"{len(executing)} EXECUTING intent(s) require reconciliation")

    # ---- journal performance ------------------------------------------
    performance = None

    if include_journal:
        initialize_trade_journal()
        performance = AnalyticsEngine().build_report()

    return OperatorHealthReport(
        timestamp=eval_utc,
        healthy=len(issues) == 0,
        issues=issues,
        cash=cash_value,
        spendable_cash=spendable_cash,
        portfolio_equity=portfolio_equity,
        unrealized_pnl=unrealized_pnl,
        equity_peak=risk_state.equity_peak,
        current_drawdown_pct=current_drawdown_pct,
        day_start_equity=risk_state.day_start_equity,
        realized_daily_pnl=risk_state.realized_daily_pnl,
        daily_pnl_pct=daily_pnl_pct,
        halted=risk_state.halted,
        halt_reason=risk_state.halt_reason,
        open_position_count=open_position_count,
        max_concurrent_positions=config.max_concurrent_positions,
        positions=snapshots,
        pending_intents_count=len(pending),
        executing_intents_count=len(executing),
        performance=performance,
        market_data=market_data,
    )


# ---------------------------------------------------------------------------
# Read-only operator CLI (Phase 4 P2)
# ---------------------------------------------------------------------------


def build_cli_parser() -> argparse.ArgumentParser:
    """
    Build the argument parser for the read-only operator reporting CLI.
    """
    parser = argparse.ArgumentParser(
        prog="python -m app.trading.reporting",
        description=(
            "Read-only operator health report for the paper-trading "
            "stack. Never executes orders or mutates trading state."
        ),
    )

    parser.add_argument(
        "--initial-cash",
        type=float,
        default=10000.0,
        help="Initial cash used to build the diagnostic engine (default: 10000.0).",
    )
    parser.add_argument(
        "--fee-rate",
        type=float,
        default=0.001,
        help="Broker fee rate for the diagnostic engine (default: 0.001).",
    )
    parser.add_argument(
        "--max-concurrent-positions",
        type=int,
        default=1,
        help=(
            "Maximum concurrent positions configured for the diagnostic "
            "engine (default: 1)."
        ),
    )
    parser.add_argument(
        "--timeframe",
        type=str,
        default="1m",
        help="Candle timeframe for the mark-price provider (default: 1m).",
    )
    parser.add_argument(
        "--no-journal",
        action="store_true",
        help="Skip journal-derived performance aggregates.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the report as strict JSON instead of a text summary.",
    )
    parser.add_argument(
        "--strict-exit",
        action="store_true",
        help=(
            "Exit with code 2 when the report is unhealthy "
            "(exit 0 otherwise)."
        ),
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    """
    Read-only operator CLI entrypoint. Returns a process exit code.
    """
    parser = build_cli_parser()
    args = parser.parse_args(argv)

    if isinstance(args.initial_cash, bool) or not math.isfinite(args.initial_cash):
        raise ValueError("--initial-cash must be a finite number")

    if args.initial_cash <= 0:
        raise ValueError("--initial-cash must be greater than zero")

    if isinstance(args.fee_rate, bool) or not math.isfinite(args.fee_rate):
        raise ValueError("--fee-rate must be a finite number")

    if args.fee_rate < 0:
        raise ValueError("--fee-rate must be non-negative")

    if (
        isinstance(args.max_concurrent_positions, bool)
        or args.max_concurrent_positions < 1
    ):
        raise ValueError("--max-concurrent-positions must be at least 1")

    # Idempotent initializers only (CREATE TABLE IF NOT EXISTS) so the
    # CLI works cleanly on a fresh database. No existing rows are touched.
    initialize_database()
    initialize_candle_database()
    initialize_position_database()
    initialize_pending_intents_database()

    try:
        engine = create_paper_trading_engine(
            initial_cash=args.initial_cash,
            fee_rate=args.fee_rate,
            risk_config=RiskConfig(
                max_concurrent_positions=args.max_concurrent_positions
            ),
            mark_price_provider=DatabaseMarkPriceProvider(
                timeframe=args.timeframe
            ),
        )

        report = build_operator_health_report(
            engine,
            include_journal=not args.no_journal,
        )
    except (ValueError, sqlite3.DatabaseError) as exc:
        # Fail closed instead of crashing: corrupt persisted state or a
        # config mismatch must still produce a diagnostic report.
        performance = None

        if not args.no_journal:
            try:
                performance = AnalyticsEngine().build_report()
            except (ValueError, sqlite3.DatabaseError):
                performance = None

        report = OperatorHealthReport(
            timestamp=datetime.now(timezone.utc),
            healthy=False,
            issues=[f"engine state load failed: {exc}"],
            cash=0.0,
            spendable_cash=None,
            portfolio_equity=None,
            unrealized_pnl=None,
            equity_peak=0.0,
            current_drawdown_pct=None,
            day_start_equity=0.0,
            realized_daily_pnl=0.0,
            daily_pnl_pct=0.0,
            halted=True,
            halt_reason=f"state load error: {exc}",
            open_position_count=0,
            max_concurrent_positions=args.max_concurrent_positions,
            positions=[],
            pending_intents_count=0,
            executing_intents_count=0,
            performance=performance,
        )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, allow_nan=False))
    else:
        print(report.format_summary())

    if args.strict_exit and not report.healthy:
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
