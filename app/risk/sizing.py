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
    fee_pct: float | None = None,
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

    if fee_pct is not None:
        if not math.isfinite(fee_pct):
            raise ValueError("fee_pct must be finite")
        if fee_pct < 0:
            raise ValueError("fee_pct cannot be negative")
        # If both fee_rate and fee_pct are provided, they must be consistent.
        # fee_pct is the authoritative source (matches broker's stored value).
        # fee_rate is an estimate; if inconsistent, prefer fee_pct and warn via behavior.
        if fee_rate != fee_pct / 100.0:
            # Recompute fee_rate from authoritative fee_pct to ensure
            # cash_quantity estimation aligns with verification arithmetic.
            fee_rate = fee_pct / 100.0

    if fee_rate > 0 and cash_available is None:
        raise ValueError("cash_available is required when fee_rate is set")

    if cash_available is not None:
        if not math.isfinite(cash_available):
            raise ValueError("cash_available must be finite")
        if cash_available < 0:
            raise ValueError("cash_available cannot be negative")

    stop_distance = abs(entry_price - stop_price)

    if stop_distance <= 0:
        raise ValueError("stop distance must be greater than zero")

    risk_amount = equity * risk_per_trade

    raw_quantity = risk_amount / stop_distance

    max_notional = equity * maximum_position_pct
    max_quantity = max_notional / entry_price

    candidates = [raw_quantity, max_quantity]

    if cash_available is not None:
        if cash_available == 0.0:
            return 0.0, risk_amount, 0.0
        cash_quantity = cash_available / (entry_price * (1 + fee_rate))
        candidates.append(cash_quantity)

    quantity = min(candidates)

    # Validate against exact broker arithmetic.
    # Broker computes: notional = q * price; fee = notional * fee_pct / 100; total = notional + fee
    # If fee_pct is not provided but fee_rate is, use fee_rate for verification.
    # If neither is provided (legacy call), assume zero fee and verify notional <= cash.
    verification_fee_pct: float
    if fee_pct is not None:
        verification_fee_pct = fee_pct
    elif fee_rate > 0:
        verification_fee_pct = fee_rate * 100.0
    else:
        verification_fee_pct = 0.0

    if cash_available is not None:
        max_iterations = 10
        for _ in range(max_iterations):
            notional = quantity * entry_price
            # Check for non-finite intermediate values
            if not math.isfinite(notional):
                quantity = 0.0
                break
            fee = notional * verification_fee_pct / 100.0
            if not math.isfinite(fee):
                quantity = 0.0
                break
            total_cost = notional + fee
            if not math.isfinite(total_cost):
                quantity = 0.0
                break
            if total_cost <= cash_available:
                break
            # Reduce quantity to the next lower representable float
            quantity = math.nextafter(quantity, 0.0)
            if quantity <= 0:
                quantity = 0.0
                break
        else:
            # No safe candidate found after bounded iterations
            quantity = 0.0

    if quantity < minimum_position_size:
        return 0.0, risk_amount, 0.0

    position_notional = quantity * entry_price

    if not math.isfinite(position_notional):
        return 0.0, risk_amount, 0.0

    return quantity, risk_amount, position_notional