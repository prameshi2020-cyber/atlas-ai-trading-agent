from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal


OrderSide = Literal["BUY", "SELL"]
PositionSide = Literal["LONG", "SHORT"]


@dataclass(slots=True)
class OrderRequest:
    symbol: str
    side: OrderSide
    quantity: float
    price: float
    timestamp: datetime
    # Client order identity. When set, the broker applies the order at
    # most once: re-submitting the same id never moves cash or positions.
    order_id: str | None = None


@dataclass(slots=True)
class Position:
    symbol: str
    side: PositionSide
    quantity: float
    entry_price: float
    entry_time: datetime
    entry_fee: float = 0.0
    stop_price: float | None = None
    trade_id: str | None = None


@dataclass(slots=True)
class ExecutionResult:
    success: bool
    symbol: str
    side: OrderSide
    quantity: float
    execution_price: float
    fee: float
    timestamp: datetime
    reason: str
    order_id: str | None = None
    # True when the broker recognised order_id as already processed and
    # returned the recorded outcome WITHOUT applying anything new.
    replayed: bool = False