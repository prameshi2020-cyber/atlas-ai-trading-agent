from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal


SignalSide = Literal["LONG", "SHORT", "FLAT", "CLOSE"]


@dataclass(slots=True)
class TradingSignal:
    symbol: str
    side: SignalSide
    price: float
    timestamp: datetime
    reason: str
    atr: float | None = None

