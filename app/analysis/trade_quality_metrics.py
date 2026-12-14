from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DrawdownSummary:
    max_drawdown: float
    peak_equity: float
    trough_equity: float


def compute_profit_factor(pnls: list[float]) -> float | None:
    """Return gross_profit / abs(gross_loss), or None when there are no losses."""
    gross_profit = sum(p for p in pnls if p > 0.0)
    gross_loss = abs(sum(p for p in pnls if p < 0.0))
    if gross_loss == 0.0:
        return None
    return gross_profit / gross_loss


def compute_payoff_ratio(pnls: list[float]) -> float | None:
    """Return avg_win / avg_loss, or None when there are no wins or no losses."""
    wins = [p for p in pnls if p > 0.0]
    losses = [abs(p) for p in pnls if p < 0.0]
    if not wins or not losses:
        return None
    return (sum(wins) / len(wins)) / (sum(losses) / len(losses))


def compute_friction_breakeven(fees: list[float], slippage_costs: list[float]) -> dict[str, float]:
    """Return total friction cost and per-trade average friction needed to break even."""
    if len(fees) != len(slippage_costs):
        raise ValueError("fees and slippage_costs must have the same length")
    total_fees = sum(float(f) for f in fees)
    total_slip = sum(float(s) for s in slippage_costs)
    total_friction = total_fees + total_slip
    count = len(fees)
    avg_friction = (total_friction / count) if count > 0 else 0.0
    return {
        "trades": float(count),
        "total_fees": total_fees,
        "total_slippage": total_slip,
        "total_friction": total_friction,
        "avg_friction_per_trade": avg_friction,
    }


def compute_max_drawdown(pnls: list[float], initial_equity: float = 10_000.0) -> DrawdownSummary:
    """Compute maximum peak-to-trough drawdown across sequential trade PnLs."""
    equity = float(initial_equity)
    peak = equity
    trough = equity
    max_dd = 0.0

    for p in pnls:
        equity += float(p)
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
            trough = equity

    return DrawdownSummary(max_drawdown=max_dd, peak_equity=peak, trough_equity=trough)
