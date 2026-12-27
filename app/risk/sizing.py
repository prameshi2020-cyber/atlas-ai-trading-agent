from __future__ import annotations

import math


def _resolve_fee_pct(
    *,
    fee_rate: float,
    fee_pct: float | None,
) -> float:
    """Resolve fee units: fee_rate is fractional, fee_pct is percentage points.

    When both are supplied, a positive fee_rate must agree with fee_pct after
    conversion. A zero fee_rate permits fee_pct-only legacy callers; conflicting
    non-zero values fail closed instead of silently selecting one.
    """
    if isinstance(fee_rate, bool) or not isinstance(fee_rate, (int, float)) or not math.isfinite(fee_rate):
        raise ValueError("fee_rate must be finite")
    if fee_rate < 0:
        raise ValueError("fee_rate cannot be negative")

    if fee_pct is not None:
        if isinstance(fee_pct, bool) or not isinstance(fee_pct, (int, float)) or not math.isfinite(fee_pct):
            raise ValueError("fee_pct must be finite")
        if fee_pct < 0:
            raise ValueError("fee_pct cannot be negative")
        fee_pct_value = float(fee_pct)
        fee_rate_pct = float(fee_rate) * 100.0
        if fee_rate > 0 and not math.isclose(fee_pct_value, fee_rate_pct, rel_tol=1e-9, abs_tol=1e-12):
            raise ValueError("fee_pct and fee_rate conflict")
        return fee_pct_value

    if fee_rate > 0:
        return float(fee_rate) * 100.0

    return 0.0


def _resolve_buy_effective_price(
    *,
    entry_price: float,
    slippage_bps: float,
) -> float:
    if slippage_bps == 0.0:
        return float(entry_price)
    return float(entry_price) * (1.0 + float(slippage_bps) / 10_000.0)


def _enforce_cash_and_fee_cap(
    *,
    quantity: float,
    effective_buy_price: float,
    cash_available: float,
    fee_pct: float,
    max_iterations: int = 32,
) -> float:
    if quantity <= 0.0 or not math.isfinite(quantity):
        return 0.0

    current = float(quantity)
    for _ in range(max_iterations):
        notional = current * effective_buy_price
        if not math.isfinite(notional):
            return 0.0

        fee = notional * fee_pct / 100.0
        if not math.isfinite(fee):
            return 0.0

        total_cost = notional + fee
        if not math.isfinite(total_cost):
            return 0.0

        if total_cost <= cash_available:
            return current

        current = math.nextafter(current, 0.0)
        if not math.isfinite(current) or current <= 0.0:
            return 0.0

    notional = current * effective_buy_price
    fee = notional * fee_pct / 100.0
    total_cost = notional + fee
    if (
        math.isfinite(notional)
        and math.isfinite(fee)
        and math.isfinite(total_cost)
        and total_cost <= cash_available
    ):
        return current

    return 0.0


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
    slippage_bps: float = 0.0,
    side: str = "LONG",
) -> tuple[float, float, float]:
    """
    Calculate risk-based position sizing with fee/slippage awareness.

    ``side`` is ``"LONG"`` (default, legacy BUY behaviour) or
    ``"SHORT"``. When the effective fee rate or slippage is positive,
    the risk-limited quantity comes from
    :func:`calculate_friction_adjusted_stop_quantity` so the realized
    loss at ``stop_price`` — including entry/exit fees and slippage —
    never exceeds ``equity * risk_per_trade``; with zero fee and zero
    slippage the legacy ``risk_amount / abs(entry_price - stop_price)``
    calculation is preserved exactly. ``cash_available`` (the cash +
    fee affordability cap) is required only for LONG/BUY entries when a
    fee is set; SHORT entries spend no cash to open.

    Returns:
        (quantity, risk_amount, position_notional)
    """
    base_values = (
        equity,
        entry_price,
        stop_price,
        risk_per_trade,
        maximum_position_pct,
        minimum_position_size,
        fee_rate,
        slippage_bps,
    )

    if not all(
        not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
        for v in base_values
    ):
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
    if slippage_bps < 0 or slippage_bps >= 10_000.0:
        raise ValueError("slippage_bps must be in [0, 10000)")

    if not isinstance(side, str):
        raise ValueError("side must be LONG or SHORT")
    normalized_side = side.strip().upper()
    if normalized_side not in ("LONG", "SHORT"):
        raise ValueError("side must be LONG or SHORT")

    effective_fee_pct = _resolve_fee_pct(fee_rate=fee_rate, fee_pct=fee_pct)
    effective_fee_rate = effective_fee_pct / 100.0

    if (
        effective_fee_rate > 0
        and cash_available is None
        and normalized_side == "LONG"
    ):
        raise ValueError("cash_available is required when fee is set")

    if cash_available is not None:
        if (
            isinstance(cash_available, bool)
            or not isinstance(cash_available, (int, float))
            or not math.isfinite(cash_available)
        ):
            raise ValueError("cash_available must be finite")
        if cash_available < 0:
            raise ValueError("cash_available cannot be negative")

    stop_distance = abs(entry_price - stop_price)
    if stop_distance <= 0:
        raise ValueError("stop distance must be greater than zero")

    risk_amount = float(equity) * float(risk_per_trade)
    if effective_fee_rate > 0.0 or float(slippage_bps) > 0.0:
        raw_quantity, _, _ = calculate_friction_adjusted_stop_quantity(
            equity=float(equity),
            entry_price=float(entry_price),
            stop_price=float(stop_price),
            risk_per_trade=float(risk_per_trade),
            side=normalized_side,
            fee_rate=effective_fee_rate,
            slippage_bps=float(slippage_bps),
        )
    else:
        raw_quantity = risk_amount / stop_distance

    max_notional = float(equity) * float(maximum_position_pct)
    max_quantity = max_notional / float(entry_price)

    candidates = [raw_quantity, max_quantity]

    effective_buy_price = _resolve_buy_effective_price(
        entry_price=float(entry_price),
        slippage_bps=float(slippage_bps),
    )

    if cash_available is not None:
        if cash_available == 0.0:
            return 0.0, risk_amount, 0.0
        cash_quantity = float(cash_available) / (
            effective_buy_price * (1.0 + effective_fee_rate)
        )
        candidates.append(cash_quantity)

    quantity = min(candidates)

    if cash_available is not None:
        quantity = _enforce_cash_and_fee_cap(
            quantity=quantity,
            effective_buy_price=effective_buy_price,
            cash_available=float(cash_available),
            fee_pct=effective_fee_pct,
        )

    if quantity <= 0.0 or quantity < float(minimum_position_size):
        return 0.0, risk_amount, 0.0

    position_notional = quantity * float(entry_price)
    if not math.isfinite(position_notional):
        return 0.0, risk_amount, 0.0

    return quantity, risk_amount, position_notional


def calculate_friction_adjusted_stop_quantity(
    *,
    equity: float,
    entry_price: float,
    stop_price: float,
    risk_per_trade: float,
    side: str = "LONG",
    fee_rate: float = 0.0,
    slippage_bps: float = 0.0,
    min_unit_loss: float = 1e-12,
) -> tuple[float, float, float]:
    """
    Calculate stop-based position size accounting for entry/exit slippage and fees.

    Returns:
        (quantity, risk_amount, unit_loss)
    """
    nums = (
        equity,
        entry_price,
        stop_price,
        risk_per_trade,
        fee_rate,
        slippage_bps,
        min_unit_loss,
    )
    if not all(
        not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
        for v in nums
    ):
        raise ValueError("all friction sizing inputs must be finite")

    if equity <= 0.0:
        raise ValueError("equity must be greater than zero")
    if entry_price <= 0.0:
        raise ValueError("entry_price must be greater than zero")
    if stop_price <= 0.0:
        raise ValueError("stop_price must be greater than zero")
    if risk_per_trade <= 0.0:
        raise ValueError("risk_per_trade must be greater than zero")
    if fee_rate < 0.0:
        raise ValueError("fee_rate cannot be negative")
    if slippage_bps < 0.0 or slippage_bps >= 10_000.0:
        raise ValueError("slippage_bps must be in [0, 10000)")
    if min_unit_loss <= 0.0:
        raise ValueError("min_unit_loss must be greater than zero")

    normalized_side = side.upper()
    if normalized_side not in ("LONG", "SHORT"):
        raise ValueError("side must be LONG or SHORT")

    if math.isclose(float(entry_price), float(stop_price), rel_tol=0.0, abs_tol=0.0):
        raise ValueError("stop distance must be greater than zero")

    s = float(slippage_bps) / 10_000.0
    f = float(fee_rate)
    ep = float(entry_price)
    sp = float(stop_price)

    if normalized_side == "LONG":
        raw_unit_loss = ep * (1.0 + s) * (1.0 + f) - sp * (1.0 - s) * (1.0 - f)
    else:
        raw_unit_loss = sp * (1.0 + s) * (1.0 + f) - ep * (1.0 - s) * (1.0 - f)

    unit_loss = max(float(min_unit_loss), raw_unit_loss)
    risk_amount = float(equity) * float(risk_per_trade)
    quantity = risk_amount / unit_loss

    if not math.isfinite(quantity) or quantity < 0.0:
        return 0.0, risk_amount, unit_loss

    return quantity, risk_amount, unit_loss
