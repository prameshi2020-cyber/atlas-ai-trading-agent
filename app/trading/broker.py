from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import math

from app.database.models import (
    initialize_paper_broker_database,
    load_broker_order,
    load_paper_broker_state,
    save_paper_broker_state,
)
from app.trading.models import (
    ExecutionResult,
    OrderRequest,
)
from app.trading.price_provider import PortfolioEquityError


class PaperBroker:
    """
    Simulated broker for paper trading.

    This broker NEVER sends real orders to an exchange.
    Orders are executed internally at the requested price.
    """

    def __init__(
        self,
        *,
        initial_cash: float = 10_000.0,
        fee_pct: float = 0.10,
        fee_rate: float | None = None,
        slippage_bps: float = 0.0,
    ) -> None:

        if not math.isfinite(initial_cash) or initial_cash <= 0:
            raise ValueError(
                "initial_cash must be greater than zero"
            )

        if fee_rate is not None:
            if not math.isfinite(fee_rate) or fee_rate < 0:
                raise ValueError(
                    "fee_rate must be non-negative"
                )

            fee_pct = fee_rate * 100

        if not math.isfinite(fee_pct) or fee_pct < 0:
            raise ValueError(
                "fee_pct must be non-negative"
            )

        if (
            not math.isfinite(slippage_bps)
            or slippage_bps < 0.0
            or slippage_bps >= 10_000.0
        ):
            raise ValueError(
                "slippage_bps must be finite and in [0, 10000)"
            )

        self.cash = initial_cash
        self.initial_cash = initial_cash
        self.fee_pct = fee_pct
        self.slippage_bps = slippage_bps
        self.positions: dict[str, float] = {}
        initialize_paper_broker_database()

    def _replay(self, order: OrderRequest) -> ExecutionResult | None:
        """
        Idempotency: if `order.order_id` was already processed, return the
        recorded outcome and apply NOTHING. The ledger row is written in
        the same transaction as the cash/position update, so a row's
        existence proves the broker applied the order.
        """
        if order.order_id is None:
            return None

        return self.lookup_order(order.order_id)

    def lookup_order(self, order_id: str) -> ExecutionResult | None:
        """
        Read-only replay probe: return the recorded outcome for `order_id`
        if it exists in the broker ledger, else None. Applies nothing.
        """
        recorded = load_broker_order(order_id)

        if recorded is None:
            return None

        filled = recorded["status"] == "FILLED"

        return ExecutionResult(
            success=filled,
            symbol=recorded["symbol"],
            side=recorded["side"],
            quantity=recorded["quantity"],
            execution_price=recorded["price"],
            fee=recorded["fee"],
            timestamp=datetime.fromisoformat(recorded["timestamp"]),
            reason=(
                "order already processed (idempotent replay)"
                if filled
                else "order was previously reversed"
            ),
            order_id=order_id,
            replayed=True,
        )

    def execute(
        self,
        order: OrderRequest,
    ) -> ExecutionResult:

        replay = self._replay(order)

        if replay is not None:
            return replay

        if not math.isfinite(order.quantity):
            return ExecutionResult(
                success=False,
                symbol=order.symbol,
                side=order.side,
                quantity=order.quantity,
                execution_price=order.price,
                fee=0.0,
                timestamp=order.timestamp,
                reason="quantity must be finite",
            )

        if order.quantity <= 0:
            return ExecutionResult(
                success=False,
                symbol=order.symbol,
                side=order.side,
                quantity=order.quantity,
                execution_price=order.price,
                fee=0.0,
                timestamp=order.timestamp,
                reason="quantity must be greater than zero",
            )

        if not math.isfinite(order.price) or order.price <= 0:
            return ExecutionResult(
                success=False,
                symbol=order.symbol,
                side=order.side,
                quantity=order.quantity,
                execution_price=order.price,
                fee=0.0,
                timestamp=order.timestamp,
                reason="price must be greater than zero",
            )

        if self.slippage_bps == 0.0:
            execution_price = order.price
        elif order.side == "BUY":
            execution_price = order.price * (1.0 + self.slippage_bps / 10_000.0)
        else:
            execution_price = order.price * (1.0 - self.slippage_bps / 10_000.0)

        if not math.isfinite(execution_price) or execution_price <= 0:
            return ExecutionResult(
                success=False,
                symbol=order.symbol,
                side=order.side,
                quantity=order.quantity,
                execution_price=order.price,
                fee=0.0,
                timestamp=order.timestamp,
                reason="execution price must be finite and positive",
            )

        notional = order.quantity * execution_price

        fee = notional * self.fee_pct / 100
        total_cost = notional + fee

        # Execution overflow: fail closed BEFORE mutating cash, positions
        # or the broker ledger.
        if not (
            math.isfinite(notional)
            and math.isfinite(fee)
            and math.isfinite(total_cost)
        ):
            return ExecutionResult(
                success=False,
                symbol=order.symbol,
                side=order.side,
                quantity=order.quantity,
                execution_price=order.price,
                fee=0.0,
                timestamp=order.timestamp,
                reason="order value must be finite",
            )

        if order.side == "BUY":

            # Pure risk-reducing short cover: a BUY that reduces (fully or
            # partially, but never flips) an existing SHORT position. Such
            # a BUY is a REQUIRED risk reduction (stop-loss, reversal
            # close, manual close) and must NEVER be trapped open by the
            # cash check, otherwise the account stays exposed to an
            # unlimited-loss SHORT it can no longer exit.
            current_qty = self.positions.get(order.symbol, 0.0)

            is_short_cover = (
                current_qty < 0.0
                and not math.isclose(current_qty, 0.0, abs_tol=1e-12)
                and (
                    order.quantity < -current_qty
                    or math.isclose(
                        order.quantity,
                        -current_qty,
                        rel_tol=1e-9,
                        abs_tol=1e-12,
                    )
                )
            )

            if not is_short_cover and total_cost > self.cash:
                return ExecutionResult(
                    success=False,
                    symbol=order.symbol,
                    side=order.side,
                    quantity=order.quantity,
                    execution_price=order.price,
                    fee=0.0,
                    timestamp=order.timestamp,
                    reason="insufficient paper cash",
                )

            # Covering a SHORT can push cash negative when the gap-up loss
            # exceeds the account balance; that negative cash is the exact
            # true loss and is persisted as-is (fail closed on restart for
            # human review). But an OVERFLOW past -inf/+inf bounds is a
            # numerical failure and fails closed before any mutation.
            new_cash = self.cash - total_cost

            if not math.isfinite(new_cash):
                return ExecutionResult(
                    success=False,
                    symbol=order.symbol,
                    side=order.side,
                    quantity=order.quantity,
                    execution_price=order.price,
                    fee=0.0,
                    timestamp=order.timestamp,
                    reason="order value must be finite",
                )

            self.cash = new_cash
            self.positions[order.symbol] = current_qty + order.quantity

        else:

            new_cash = self.cash + (notional - fee)

            if not math.isfinite(new_cash):
                return ExecutionResult(
                    success=False,
                    symbol=order.symbol,
                    side=order.side,
                    quantity=order.quantity,
                    execution_price=order.price,
                    fee=0.0,
                    timestamp=order.timestamp,
                    reason="order value must be finite",
                )

            self.cash += notional - fee

            self.positions[order.symbol] = (
                self.positions.get(order.symbol, 0.0)
                - order.quantity
            )

        ledger_row = None

        if order.order_id is not None:
            ledger_row = {
                "order_id": order.order_id,
                "symbol": order.symbol,
                "side": order.side,
                "quantity": order.quantity,
                "price": execution_price,
                "fee": fee,
                "timestamp": order.timestamp.isoformat(),
            }

        try:
            self.save_state(order=ledger_row)
        except Exception:
            # Nothing was committed (cash, positions and ledger share one
            # transaction): undo the in-memory change so memory and disk
            # agree, then surface the failure.
            self._undo_in_memory(order, fee, execution_price=execution_price)
            raise

        return ExecutionResult(
            success=True,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            execution_price=execution_price,
            fee=fee,
            timestamp=order.timestamp,
            reason="paper order executed",
            order_id=order.order_id,
        )

    def _undo_in_memory(
        self,
        order: OrderRequest,
        fee: float,
        execution_price: float | None = None,
    ) -> None:
        price = order.price if execution_price is None else execution_price
        notional = order.quantity * price

        if order.side == "BUY":
            self.cash += notional + fee
            remaining = self.positions.get(order.symbol, 0.0) - order.quantity
        else:
            self.cash -= notional - fee
            remaining = self.positions.get(order.symbol, 0.0) + order.quantity

        if math.isclose(remaining, 0.0, abs_tol=1e-12):
            self.positions.pop(order.symbol, None)
        else:
            self.positions[order.symbol] = remaining

    def execute_market_order(
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        timestamp,
        order_id: str | None = None,
    ) -> ExecutionResult:

        order = OrderRequest(
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            timestamp=timestamp,
            order_id=order_id,
        )

        return self.execute(order)

    def reverse_execution(
        self,
        result: ExecutionResult,
    ) -> None:
        if not result.success:
            raise ValueError(
                "cannot reverse failed execution"
            )

        if result.quantity <= 0:
            raise ValueError(
                "execution quantity must be greater than zero"
            )

        if result.execution_price <= 0:
            raise ValueError(
                "execution price must be greater than zero"
            )

        notional = (
            result.quantity * result.execution_price
        )

        previous_cash = self.cash
        previous_positions = dict(self.positions)

        try:
            if result.side == "BUY":
                self.cash += notional + result.fee

                current_quantity = self.positions.get(
                    result.symbol,
                    0.0,
                )

                new_quantity = (
                    current_quantity - result.quantity
                )

            else:
                self.cash -= notional - result.fee

                current_quantity = self.positions.get(
                    result.symbol,
                    0.0,
                )

                new_quantity = (
                    current_quantity + result.quantity
                )

            if math.isclose(
                new_quantity,
                0.0,
                abs_tol=1e-12,
            ):
                self.positions.pop(
                    result.symbol,
                    None,
                )
            else:
                self.positions[result.symbol] = new_quantity

            self.save_state(reversed_order_id=result.order_id)
        except BaseException:
            self._undo_reverse_in_memory(
                previous_cash=previous_cash,
                previous_positions=previous_positions,
            )
            raise

    def _undo_reverse_in_memory(
        self,
        *,
        previous_cash: float,
        previous_positions: dict[str, float],
    ) -> None:
        self.cash = previous_cash
        self.positions = dict(previous_positions)

    def equity(
        self,
        *,
        symbol: str,
        market_price: float,
    ) -> float:

        if not math.isfinite(market_price) or market_price <= 0:
            raise ValueError(
                "market_price must be greater than zero"
            )

        position_quantity = self.positions.get(symbol, 0.0)
        position_value = position_quantity * market_price

        return self.cash + position_value

    def spendable_cash(
        self,
        *,
        mark_prices: Mapping[str, float],
    ) -> float:
        """
        Read-only cash available for NEW LONG risk.

        Reserves the full cover cost (quantity at the current mark, plus
        the closing fee) of every open SHORT, so a new LONG can never
        spend cash the SHORT may need to be bought back. Returns
        ``max(0.0, free_cash)``: with no open SHORTs this is exactly the
        broker cash (P1/P2/P3 parity). Fail-closed: any non-finite cash,
        non-finite quantity, or missing/invalid mark price for an open
        SHORT raises PortfolioEquityError instead of silently reserving
        less than the true cover cost.
        """
        if not math.isfinite(self.cash):
            raise PortfolioEquityError("broker cash must be finite")

        short_reserve = 0.0

        for symbol, quantity in self.positions.items():
            if not math.isfinite(quantity):
                raise PortfolioEquityError(
                    f"broker position quantity must be finite: {symbol}"
                )

            if math.isclose(quantity, 0.0, abs_tol=1e-12):
                continue

            if quantity > 0:
                continue  # LONG positions do not reserve cash

            # Open SHORT: the cover cost must be knowable NOW.
            if symbol not in mark_prices:
                raise PortfolioEquityError(
                    f"missing mark price for open position: {symbol}"
                )

            price = mark_prices[symbol]

            if (
                isinstance(price, bool)
                or not isinstance(price, (int, float))
                or not math.isfinite(price)
                or price <= 0
            ):
                raise PortfolioEquityError(
                    f"invalid mark price for {symbol}: {price!r}"
                )

            cover_cost = (
                abs(quantity)
                * float(price)
                * (1.0 + self.fee_pct / 100.0)
            )

            if not math.isfinite(cover_cost):
                raise PortfolioEquityError(
                    f"non-finite short cover cost for {symbol}"
                )

            short_reserve += cover_cost

            if not math.isfinite(short_reserve):
                raise PortfolioEquityError("non-finite short cover reserve")

        free_cash = self.cash - short_reserve

        if not math.isfinite(free_cash):
            raise PortfolioEquityError("non-finite spendable cash")

        return max(0.0, free_cash)

    def portfolio_equity(
        self,
        *,
        mark_prices: Mapping[str, float],
    ) -> float:
        if isinstance(self.cash, bool) or not isinstance(
            self.cash, (int, float)
        ):
            raise PortfolioEquityError(
                f"broker cash must be numeric: {self.cash!r}"
            )

        if not math.isfinite(self.cash):
            raise PortfolioEquityError("broker cash must be finite")

        total_equity = float(self.cash)

        for symbol, quantity in self.positions.items():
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

            if math.isclose(float(quantity), 0.0, abs_tol=1e-12):
                continue

            if symbol not in mark_prices:
                raise PortfolioEquityError(
                    f"missing mark price for open position: {symbol}"
                )

            price = mark_prices[symbol]

            if (
                isinstance(price, bool)
                or not isinstance(price, (int, float))
                or not math.isfinite(price)
                or price <= 0
            ):
                raise PortfolioEquityError(
                    f"invalid mark price for {symbol}: {price!r}"
                )

            position_value = float(quantity) * float(price)

            if not math.isfinite(position_value):
                raise PortfolioEquityError(
                    f"non-finite position value for {symbol}"
                )

            total_equity += position_value

            if not math.isfinite(total_equity):
                raise PortfolioEquityError("non-finite portfolio equity")

        return total_equity

    def conservative_equity(
        self,
        *,
        mark_prices: Mapping[str, float],
        slippage_bps: float = 0.0,
        fee_rate: float = 0.0,
    ) -> float:
        if isinstance(self.cash, bool) or not isinstance(
            self.cash, (int, float)
        ):
            raise PortfolioEquityError(
                f"broker cash must be numeric: {self.cash!r}"
            )

        if not math.isfinite(self.cash):
            raise PortfolioEquityError("broker cash must be finite")

        if (
            isinstance(slippage_bps, bool)
            or not isinstance(slippage_bps, (int, float))
            or not math.isfinite(slippage_bps)
        ):
            raise PortfolioEquityError(
                f"slippage_bps must be finite numeric: {slippage_bps!r}"
            )

        if slippage_bps < 0.0 or slippage_bps >= 10_000.0:
            raise PortfolioEquityError(
                f"slippage_bps must be in [0, 10000): {slippage_bps!r}"
            )

        if (
            isinstance(fee_rate, bool)
            or not isinstance(fee_rate, (int, float))
            or not math.isfinite(fee_rate)
        ):
            raise PortfolioEquityError(
                f"fee_rate must be finite numeric: {fee_rate!r}"
            )

        if fee_rate < 0.0:
            raise PortfolioEquityError(
                f"fee_rate cannot be negative: {fee_rate!r}"
            )

        s = float(slippage_bps) / 10_000.0
        f = float(fee_rate)
        total_equity = float(self.cash)

        for symbol, quantity in self.positions.items():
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

            qty = float(quantity)
            if math.isclose(qty, 0.0, abs_tol=1e-12):
                continue

            if symbol not in mark_prices:
                raise PortfolioEquityError(
                    f"missing mark price for open position: {symbol}"
                )

            price = mark_prices[symbol]
            if (
                isinstance(price, bool)
                or not isinstance(price, (int, float))
                or not math.isfinite(price)
                or price <= 0
            ):
                raise PortfolioEquityError(
                    f"invalid mark price for {symbol}: {price!r}"
                )

            mark = float(price)
            if qty > 0.0:
                adjusted_value = qty * mark * (1.0 - s) * (1.0 - f)
            else:
                abs_qty = abs(qty)
                adjusted_value = -(abs_qty * mark * (1.0 + s) * (1.0 + f))

            if not math.isfinite(adjusted_value):
                raise PortfolioEquityError(
                    f"non-finite conservative value for {symbol}"
                )

            total_equity += adjusted_value

            if not math.isfinite(total_equity):
                raise PortfolioEquityError(
                    "non-finite conservative portfolio equity"
                )

        return total_equity

    def save_state(
        self,
        *,
        order: dict | None = None,
        reversed_order_id: str | None = None,
    ) -> None:
        persisted_positions = {
            symbol: quantity
            for symbol, quantity in self.positions.items()
            if not math.isclose(
                quantity,
                0.0,
                abs_tol=1e-12,
            )
        }

        save_paper_broker_state(
            cash=self.cash,
            positions=persisted_positions,
            order=order,
            reversed_order_id=reversed_order_id,
        )

    def load_state(self) -> bool:
        state = load_paper_broker_state()

        if state is None:
            return False

        cash, positions = state

        if isinstance(cash, bool) or not isinstance(cash, (int, float)):
            raise ValueError("persisted broker cash must be numeric")

        if not math.isfinite(cash):
            raise ValueError("persisted broker cash must be finite")

        for symbol, quantity in positions.items():
            if isinstance(quantity, bool) or not isinstance(
                quantity, (int, float)
            ):
                raise ValueError(
                    f"persisted broker quantity must be numeric: {symbol}"
                )

            if not math.isfinite(quantity):
                raise ValueError(
                    f"persisted broker quantity must be finite: {symbol}"
                )

            if math.isclose(quantity, 0.0, abs_tol=1e-12):
                raise ValueError(
                    f"persisted broker quantity cannot be zero: {symbol}"
                )

        has_open_long = any(quantity > 0.0 for quantity in positions.values())

        if cash < 0 and not has_open_long:
            raise ValueError("persisted broker cash cannot be negative")

        self.cash = cash
        self.positions = positions

        return True

    def restore_state(
        self,
        *,
        cash: float,
        positions: dict[str, float],
        reversed_order_id: str | None = None,
    ) -> None:
        """
        Restore cash/positions after a failed multi-step operation. If the
        undone order carried an id, its ledger row is marked REVERSED in the
        same transaction, so "ledger row FILLED" keeps meaning "the broker
        applied this order and it was not rolled back".
        """
        if isinstance(cash, bool) or not isinstance(cash, (int, float)):
            raise ValueError("restored broker cash must be numeric")

        if not math.isfinite(cash):
            raise ValueError("restored broker cash must be finite")

        # Normalise the snapshot: after a full close the in-memory broker
        # keeps a flat 0.0 entry for that symbol, so a snapshot taken later
        # legitimately contains one. A flat entry is not a position; drop it
        # BEFORE validation so rolling back an unrelated failed operation can
        # never itself fail (and mask the original exception). Every nonzero
        # quantity, long or short, is preserved exactly.
        normalized: dict[str, float] = {}

        for symbol, quantity in positions.items():
            if isinstance(quantity, bool) or not isinstance(
                quantity, (int, float)
            ):
                raise ValueError(
                    f"restored broker quantity must be numeric: {symbol}"
                )

            if not math.isfinite(quantity):
                raise ValueError(
                    f"restored broker quantity must be finite: {symbol}"
                )

            if math.isclose(
                quantity,
                0.0,
                abs_tol=1e-12,
            ):
                continue

            normalized[symbol] = quantity

        has_open_long = any(quantity > 0.0 for quantity in normalized.values())

        if cash < 0 and not has_open_long:
            raise ValueError("restored broker cash cannot be negative")

        self.cash = cash
        self.positions = normalized

        self.save_state(reversed_order_id=reversed_order_id)