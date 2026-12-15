from __future__ import annotations

import math
import threading
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.risk.manager import RiskManager
from app.trading.broker import PaperBroker
from app.trading.models import ExecutionResult
from app.trading.position_manager import PositionManager
from app.trading.journal import (
    initialize_trade_journal,
    save_trade,
)
from app.trading.price_provider import MarkPriceProvider, PortfolioEquityError

REPLAY_REASON = "order id already processed; reconciliation required"


def _replay_failure(result: ExecutionResult) -> ExecutionResult:
    return ExecutionResult(
        success=False,
        symbol=result.symbol,
        side=result.side,
        quantity=result.quantity,
        execution_price=result.execution_price,
        fee=result.fee,
        timestamp=result.timestamp,
        reason=REPLAY_REASON,
        order_id=result.order_id,
        replayed=True,
    )


@dataclass(slots=True)
class TradeExecution:
    result: ExecutionResult
    pnl: float | None = None
    trade_id: str | None = None


def verify_holdings_consistency(
    broker: PaperBroker,
    position_manager: PositionManager,
) -> dict[str, float]:
    """
    Read-only cross-check of broker holdings against PositionManager records.

    Returns the non-zero broker holdings as ``{symbol: signed quantity}``.
    Raises PortfolioEquityError on any mismatch: a non-finite broker
    quantity, a broker holding without a matching record, a signed
    quantity mismatch, or a record without a broker holding. Flat
    in-memory entries (``abs_tol=1e-12``) are ignored; sign-aware
    comparison uses ``rel_tol=1e-9, abs_tol=1e-9``.

    This is a pure comparison: it mutates nothing and touches no
    deferred-intent machinery, so it is safe at startup in both legacy
    and deferred modes and before every entry.
    """
    held: dict[str, float] = {}

    for symbol, quantity in broker.positions.items():
        if isinstance(quantity, bool) or not isinstance(
            quantity, (int, float)
        ):
            raise PortfolioEquityError(
                f"broker position quantity must be numeric: "
                f"{symbol}: {quantity!r}"
            )

        if not math.isfinite(quantity):
            raise PortfolioEquityError(
                f"broker position quantity must be finite: {symbol}"
            )

        if math.isclose(quantity, 0.0, abs_tol=1e-12):
            continue

        held[symbol] = quantity

    records = {
        position.symbol: position
        for position in position_manager.all_positions()
    }

    for symbol, quantity in held.items():
        record = records.get(symbol)
        if record is None:
            raise PortfolioEquityError(
                f"holdings mismatch: broker holds {symbol} ({quantity}) "
                f"without a position record"
            )

        expected = (
            record.quantity if record.side == "LONG" else -record.quantity
        )

        if not math.isclose(quantity, expected, rel_tol=1e-9, abs_tol=1e-9):
            raise PortfolioEquityError(
                f"holdings mismatch for {symbol}: "
                f"broker={quantity}, position={expected}"
            )

    for symbol in records:
        if symbol not in held:
            raise PortfolioEquityError(
                f"holdings mismatch: position record exists for {symbol} "
                f"without a broker holding"
            )

    return held


class ExecutionEngine:
    """
    Serialized by design: callers (runner/orchestrator) invoke open/close
    one at a time on a single thread. No locking is provided; do not call
    one engine instance concurrently from multiple threads.
    """

    def __init__(
        self,
        *,
        broker: PaperBroker,
        risk_manager: RiskManager,
        position_manager: PositionManager,
        mark_price_provider: MarkPriceProvider | None = None,
        max_mark_age: timedelta | None = None,
    ) -> None:
        if max_mark_age is not None and max_mark_age < timedelta(0):
            raise ValueError("max_mark_age cannot be negative")

        self.broker = broker
        self.risk_manager = risk_manager
        self.position_manager = position_manager
        self.mark_price_provider = mark_price_provider
        self.max_mark_age = max_mark_age

        # Serializes open/close so the multi-step broker -> position ->
        # risk state -> journal sequences cannot interleave even if a
        # future caller goes multi-threaded.
        self._lock = threading.RLock()

        initialize_trade_journal()

    def open_position(
        self,
        *,
        symbol: str,
        side: str,
        entry_price: float,
        stop_price: float,
        timestamp: datetime,
        order_id: str | None = None,
        trade_id: str | None = None,
    ) -> TradeExecution:
        with self._lock:
            return self._open_position_locked(
                symbol=symbol,
                side=side,
                entry_price=entry_price,
                stop_price=stop_price,
                timestamp=timestamp,
                order_id=order_id,
                trade_id=trade_id,
            )

    def _open_position_locked(
        self,
        *,
        symbol: str,
        side: str,
        entry_price: float,
        stop_price: float,
        timestamp: datetime,
        order_id: str | None = None,
        trade_id: str | None = None,
    ) -> TradeExecution:
        if self.position_manager.has_position(symbol):
            original_position = self.position_manager.get_position(symbol)
            result = ExecutionResult(
                success=False,
                symbol=symbol,
                side="BUY" if side == "LONG" else "SELL",
                quantity=0.0,
                execution_price=entry_price,
                fee=0.0,
                timestamp=timestamp,
                reason="position already exists",
            )

            return TradeExecution(result=result, trade_id=(original_position.trade_id if original_position is not None else None))

        # A replayed order proves this exact order was already applied by
        # the broker during a prior (crashed) execution attempt. Fail
        # closed with RECONCILE_REQUIRED and leave the intent EXECUTING
        # for startup reconciliation instead of misclassifying it as an
        # equity failure.
        if order_id is not None:
            replayed = self.broker.lookup_order(order_id)
            if replayed is not None:
                return TradeExecution(result=_replay_failure(replayed))

        equity, mark_prices = self._calculate_portfolio_valuation(
            symbol=symbol,
            entry_price=entry_price,
            timestamp=timestamp,
        )

        # Friction-adjusted stop sizing applies to both sides: LONG and
        # SHORT entries pass side/fee/slippage so the realized loss at
        # the stop (entry+exit fees and slippage included) stays within
        # the risk budget. Only LONG/BUY spends cash to open, so only it
        # passes a cash_available affordability cap; SHORT passes None.
        cash_available: float | None = None
        if side == "LONG":
            # Short-collateral reservation: a new LONG can never spend
            # cash an open SHORT may need to be bought back (cover cost
            # at the current mark plus the closing fee).
            cash_available = self.broker.spendable_cash(
                mark_prices=mark_prices,
            )

        decision = self.risk_manager.evaluate_trade(
            equity=equity,
            entry_price=entry_price,
            stop_price=stop_price,
            timestamp=timestamp,
            side=side,
            fee_rate=self.broker.fee_pct / 100.0,
            fee_pct=self.broker.fee_pct,
            cash_available=cash_available,
            slippage_bps=getattr(self.broker, "slippage_bps", 0.0),
        )

        if not decision.allowed:
            result = ExecutionResult(
                success=False,
                symbol=symbol,
                side="BUY" if side == "LONG" else "SELL",
                quantity=0.0,
                execution_price=entry_price,
                fee=0.0,
                timestamp=timestamp,
                reason=decision.reason,
            )

            return TradeExecution(result=result)

        order_side = "BUY" if side == "LONG" else "SELL"

        order_kwargs = {} if order_id is None else {"order_id": order_id}

        result = self.broker.execute_market_order(
            symbol=symbol,
            side=order_side,
            quantity=decision.quantity,
            price=entry_price,
            timestamp=timestamp,
            **order_kwargs,
        )

        if result.replayed:
            # The broker already processed this order id. Never build a
            # position, journal row or rollback on top of an order whose
            # earlier handling we cannot see: fail closed.
            return TradeExecution(result=_replay_failure(result))

        if not result.success:
            return TradeExecution(result=result)

        try:
            position_kwargs = {} if trade_id is None else {"trade_id": trade_id}

            opened_position = self.position_manager.open_position(
                result=result,
                stop_price=stop_price,
                **position_kwargs,
            )
        except Exception as exc:
            self.broker.reverse_execution(result)

            return TradeExecution(
                result=ExecutionResult(
                    success=False,
                    symbol=symbol,
                    side=order_side,
                    quantity=decision.quantity,
                    execution_price=entry_price,
                    fee=result.fee,
                    timestamp=timestamp,
                    reason=str(exc),
                )
            )

        try:
            registered = self.risk_manager.register_position_open()

            if not registered:
                raise RuntimeError(
                    "risk manager rejected position registration"
                )

        except Exception as exc:
            self.position_manager.rollback_open_position(
                result=result,
            )

            self.broker.reverse_execution(result)

            return TradeExecution(
                result=ExecutionResult(
                    success=False,
                    symbol=symbol,
                    side=order_side,
                    quantity=decision.quantity,
                    execution_price=entry_price,
                    fee=result.fee,
                    timestamp=timestamp,
                    reason=str(exc),
                )
            )

        return TradeExecution(
            result=result,
            trade_id=opened_position.trade_id,
        )

    def close_position(
        self,
        *,
        symbol: str,
        exit_price: float,
        timestamp: datetime,
        quantity: float | None = None,
        exit_reason: str | None = None,
        order_id: str | None = None,
    ) -> TradeExecution:
        with self._lock:
            return self._close_position_locked(
                symbol=symbol,
                exit_price=exit_price,
                timestamp=timestamp,
                quantity=quantity,
                exit_reason=exit_reason,
                order_id=order_id,
            )

    def _close_position_locked(
        self,
        *,
        symbol: str,
        exit_price: float,
        timestamp: datetime,
        quantity: float | None = None,
        exit_reason: str | None = None,
        order_id: str | None = None,
    ) -> TradeExecution:
        position = self.position_manager.get_position(symbol)

        if position is None:
            result = ExecutionResult(
                success=False,
                symbol=symbol,
                side="SELL",
                quantity=0.0,
                execution_price=exit_price,
                fee=0.0,
                timestamp=timestamp,
                reason="no open position",
            )
            return TradeExecution(result=result)

        close_quantity = (
            position.quantity
            if quantity is None
            else quantity
        )

        if close_quantity <= 0:
            result = ExecutionResult(
                success=False,
                symbol=symbol,
                side="SELL" if position.side == "LONG" else "BUY",
                quantity=0.0,
                execution_price=exit_price,
                fee=0.0,
                timestamp=timestamp,
                reason="close quantity must be greater than zero",
            )
            return TradeExecution(result=result)

        if close_quantity > position.quantity:
            result = ExecutionResult(
                success=False,
                symbol=symbol,
                side="SELL" if position.side == "LONG" else "BUY",
                quantity=0.0,
                execution_price=exit_price,
                fee=0.0,
                timestamp=timestamp,
                reason="close quantity cannot exceed position",
            )
            return TradeExecution(result=result)

        # Replay pre-check (mirrors open_position): an already-applied
        # close order must surface as a replay failure for startup
        # reconciliation, not as a holdings mismatch caused by the
        # post-commit broker state.
        if order_id is not None:
            replayed = self.broker.lookup_order(order_id)
            if replayed is not None:
                return TradeExecution(result=_replay_failure(replayed))

        # Same-symbol exit consistency: never execute a close when the
        # broker holding disagrees with the PositionManager record for
        # the symbol being closed (executing would create/flip a broker
        # position or leave a residual holding with no record). Other
        # symbols' holdings and mark prices are irrelevant to an exit
        # and are not consulted.
        broker_quantity = self.broker.positions.get(symbol, 0.0)
        expected_quantity = (
            position.quantity
            if position.side == "LONG"
            else -position.quantity
        )
        if (
            isinstance(broker_quantity, bool)
            or not isinstance(broker_quantity, (int, float))
            or not math.isfinite(broker_quantity)
            or not math.isclose(
                float(broker_quantity),
                expected_quantity,
                rel_tol=1e-9,
                abs_tol=1e-9,
            )
        ):
            result = ExecutionResult(
                success=False,
                symbol=symbol,
                side="SELL" if position.side == "LONG" else "BUY",
                quantity=0.0,
                execution_price=exit_price,
                fee=0.0,
                timestamp=timestamp,
                reason=(
                    f"holdings mismatch for {symbol}: "
                    f"broker={broker_quantity!r}, "
                    f"position={expected_quantity!r}"
                ),
            )
            return TradeExecution(result=result)

        original_position = deepcopy(position)
        original_risk_state = deepcopy(
            self.risk_manager.state
        )

        original_cash = self.broker.cash
        original_positions = self.broker.positions.copy()

        order_side = (
            "SELL"
            if position.side == "LONG"
            else "BUY"
        )

        close_order_kwargs = {} if order_id is None else {"order_id": order_id}

        result = self.broker.execute_market_order(
            symbol=symbol,
            side=order_side,
            quantity=close_quantity,
            price=exit_price,
            timestamp=timestamp,
            **close_order_kwargs,
        )

        if result.replayed:
            return TradeExecution(result=_replay_failure(result))

        if not result.success:
            return TradeExecution(result=result)

        try:
            closed_position, pnl = self.position_manager.close_position(
                result=result,
            )

            if close_quantity == position.quantity:
                self.risk_manager.register_position_close()

            self.risk_manager.record_realized_pnl(
                pnl=pnl,
                timestamp=timestamp,
            )

            # Post-close flat-book drawdown enforcement: once the LAST
            # position is closed, the portfolio is pure cash, so the
            # realized PnL that just landed is the full equity picture.
            # Enforce (and persist) the drawdown halt immediately instead
            # of waiting for a future entry signal to observe it.
            if (
                self.position_manager.position_count() == 0
                and all(
                    math.isclose(q, 0.0, abs_tol=1e-12)
                    for q in self.broker.positions.values()
                )
            ):
                if (
                    math.isfinite(self.broker.cash)
                    and self.broker.cash > 0
                ):
                    self.risk_manager.update_equity(
                        equity=self.broker.cash,
                        timestamp=timestamp,
                    )
                else:
                    # Insolvent flat book (e.g. an underwater short was
                    # covered for more than the account held): halt the
                    # account for human review; P3 keeps negative cash
                    # rejected on restart.
                    self.risk_manager.state.halted = True
                    self.risk_manager.state.halt_reason = (
                        "account equity depleted"
                    )
                    self.risk_manager.save_state()

            save_trade(
                trade_id=original_position.trade_id,
                symbol=original_position.symbol,
                side=original_position.side,
                quantity=result.quantity,
                entry_price=original_position.entry_price,
                exit_price=result.execution_price,
                entry_time=original_position.entry_time,
                exit_time=result.timestamp,
                pnl=pnl,
                fee=(
                    original_position.entry_fee
                    * result.quantity
                    / original_position.quantity
                    + result.fee
                ),
                status="CLOSED",
                exit_reason=exit_reason,
            )
        except Exception:
            try:
                self.position_manager.restore_position(
                    original_position,
                )
            finally:
                self.risk_manager.restore_state(
                    original_risk_state,
                )

                # Mark the undone order REVERSED in the ledger (only when it
                # carried an id; anonymous orders have no ledger row and keep
                # the original call shape).
                restore_kwargs = (
                    {}
                    if result.order_id is None
                    else {"reversed_order_id": result.order_id}
                )

                self.broker.restore_state(
                    cash=original_cash,
                    positions=original_positions,
                    **restore_kwargs,
                )

            raise

        return TradeExecution(
            result=result,
            pnl=pnl,
            trade_id=original_position.trade_id,
        )

    def _verify_holdings_consistency(self) -> dict[str, float]:
        return verify_holdings_consistency(
            self.broker, self.position_manager
        )

    def _calculate_portfolio_valuation(
        self,
        *,
        symbol: str,
        entry_price: float,
        timestamp: datetime,
    ) -> tuple[float, dict[str, float]]:
        if (
            isinstance(entry_price, bool)
            or not isinstance(entry_price, (int, float))
            or not math.isfinite(entry_price)
            or entry_price <= 0
        ):
            raise PortfolioEquityError("entry_price must be greater than zero")

        # Timezone validation is unconditional: max_mark_age=None disables
        # only the staleness limit, never timezone or future-time checks.
        if (
            not isinstance(timestamp, datetime)
            or timestamp.tzinfo is None
            or timestamp.utcoffset() is None
        ):
            raise PortfolioEquityError(
                "portfolio equity requires a timezone-aware timestamp"
            )

        evaluation_time = timestamp.astimezone(timezone.utc)

        held = self._verify_holdings_consistency()

        mark_prices: dict[str, float] = {symbol: float(entry_price)}
        other_open_symbols = sorted(s for s in held if s != symbol)

        if other_open_symbols:
            if self.mark_price_provider is None:
                raise PortfolioEquityError(
                    "mark_price_provider is required to value open positions: "
                    + ", ".join(other_open_symbols)
                )

            for open_symbol in other_open_symbols:
                quote = self.mark_price_provider.get_mark_quote(
                    open_symbol, evaluation_time=timestamp
                )
                if quote is None:
                    raise PortfolioEquityError(
                        f"missing mark quote for open position: {open_symbol}"
                    )

                if (
                    isinstance(quote.price, bool)
                    or not isinstance(quote.price, (int, float))
                    or not math.isfinite(quote.price)
                    or quote.price <= 0
                ):
                    raise PortfolioEquityError(
                        f"invalid mark quote price for {open_symbol}: "
                        f"{quote.price!r}"
                    )

                if not isinstance(quote.timestamp, datetime) or (
                    quote.timestamp.tzinfo is None
                    or quote.timestamp.utcoffset() is None
                ):
                    raise PortfolioEquityError(
                        f"mark quote timestamp for {open_symbol} must be "
                        f"timezone-aware"
                    )

                quote_time = quote.timestamp.astimezone(timezone.utc)

                if quote_time > evaluation_time:
                    raise PortfolioEquityError(
                        f"mark quote timestamp for {open_symbol} is in "
                        f"the future"
                    )

                if self.max_mark_age is not None:
                    age = evaluation_time - quote_time

                    if age > self.max_mark_age:
                        raise PortfolioEquityError(
                            f"stale mark quote for {open_symbol}: "
                            f"age={age} exceeds max_mark_age={self.max_mark_age}"
                        )

                mark_prices[open_symbol] = float(quote.price)

        equity = self.broker.portfolio_equity(mark_prices=mark_prices)

        if not math.isfinite(equity) or equity <= 0.0:
            raise PortfolioEquityError(
                "portfolio equity must be greater than zero"
            )

        return equity, mark_prices

    def _calculate_portfolio_equity(
        self,
        *,
        symbol: str,
        entry_price: float,
        timestamp: datetime,
    ) -> float:
        equity, _ = self._calculate_portfolio_valuation(
            symbol=symbol,
            entry_price=entry_price,
            timestamp=timestamp,
        )

        return equity