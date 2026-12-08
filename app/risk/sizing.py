from __future__ import annotations

import math


def calculate_position_size(
    *,
    equity: float,
    entry_price: float,
    stop_price: float,
    risk_per_trade: float,
    maximum_position_pct: float = 1.0,
    minimum_position_size: float = 0.0,
    fee_rate: float = 0.0,
    cash_available: float | None = None,
) -> tuple[float, float, float]:
    """
    Calculate risk-based position sizing.

    Returns:
        quantity
        risk_amount
        position_notional
    """

    values = (
        equity,
        entry_price,
        stop_price,
        risk_per_trade,
        maximum_position_pct,
        minimum_position_size,
        fee_rate,
    )

    if not all(math.isfinite(value) for value in values):
        raise ValueError("all sizing inputs must be finite")

    if equity <= 0:
        raise ValueError("equity must be greater than zero")

    if entry_price <= 0:
        raise ValueError("entry_price must be greater than zero")

    if stop_price <= 0:
        raise ValueError("stop_price must be greater than zero")

    if risk_per_trade <= 0:
        raise ValueError("risk_per_trade must be greater than zero")

    if maximum_position_pct <= 0:
        raise ValueError("maximum_position_pct must be greater than zero")

    if minimum_position_size < 0:
        raise ValueError("minimum_position_size cannot be negative")

    if fee_rate < 0:
        raise ValueError("fee_rate cannot be negative")

    if fee_rate > 0 and cash_available is None:
        raise ValueError("cash_available is required when fee_rate is set")

    if cash_available is not None:
        if not math.isfinite(cash_available) or cash_available <= 0:
            raise ValueError("cash_available must be greater than zero")

    stop_distance = abs(entry_price - stop_price)

    if stop_distance <= 0:
        raise ValueError("stop distance must be greater than zero")

    risk_amount = equity * risk_per_trade

    raw_quantity = risk_amount / stop_distance

    max_notional = equity * maximum_position_pct
    max_quantity = max_notional / entry_price

    candidates = [raw_quantity, max_quantity]

    if cash_available is not None:
        cash_quantity = cash_available / (entry_price * (1 + fee_rate))
        candidates.append(cash_quantity)

    quantity = min(candidates)

    if quantity < minimum_position_size:
        return 0.0, risk_amount, 0.0

    position_notional = quantity * entry_price

    return quantity, risk_amount, position_notional