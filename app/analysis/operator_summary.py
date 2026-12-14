from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from app.analysis.expectancy_thresholds import build_ratio_scenarios
from app.analysis.journal_analytics import compute_trade_expectancy
from app.analysis.trade_quality_metrics import (
    compute_friction_breakeven,
    compute_max_drawdown,
    compute_payoff_ratio,
    compute_profit_factor,
)


def build_journal_summary_from_db(
    db_path: str | Path = "data/atlas.db",
    slippage_bps: float = 5.0,
    initial_equity: float = 10_000.0,
) -> dict[str, Any]:
    """Build a consolidated analytics and risk summary from data/atlas.db without mutating state."""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}")

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

        closed_rows: list[dict[str, Any]] = []
        if "trade_journal" in tables:
            closed_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM trade_journal WHERE status='CLOSED' OR exit_price IS NOT NULL ORDER BY id"
                ).fetchall()
            ]

        risk_row: dict[str, Any] | None = None
        if "risk_state" in tables:
            r = conn.execute("SELECT * FROM risk_state LIMIT 1").fetchone()
            if r is not None:
                risk_row = dict(r)

        open_positions_count = 0
        if "positions" in tables:
            open_positions_count = int(
                conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
            )

        intents_by_status: dict[str, int] = {}
        if "pending_intents" in tables:
            for r in conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM pending_intents GROUP BY status ORDER BY status"
            ).fetchall():
                intents_by_status[str(r["status"])] = int(r["cnt"])
    finally:
        conn.close()

    pnls = [float(r["pnl"]) for r in closed_rows if r.get("pnl") is not None]
    fees = [float(r.get("fee") or 0.0) for r in closed_rows]

    s = float(slippage_bps) / 10_000.0
    slip_costs: list[float] = []
    for r in closed_rows:
        qty = float(r.get("quantity") or 0.0)
        entry_px = float(r.get("entry_price") or 0.0)
        exit_px = float(r.get("exit_price") or 0.0)
        side = (r.get("side") or "").upper()
        fee = float(r.get("fee") or 0.0)
        net_pnl = float(r.get("pnl") or 0.0)
        if qty > 0.0 and entry_px > 0.0 and exit_px > 0.0 and side in ("LONG", "SHORT"):
            gross_raw = (
                (exit_px / (1.0 - s) - entry_px / (1.0 + s)) * qty
                if side == "LONG"
                else (entry_px / (1.0 - s) - exit_px / (1.0 + s)) * qty
            )
            slip_costs.append(max(0.0, gross_raw - (net_pnl + fee)))
        else:
            slip_costs.append(0.0)

    expectancy_stats = compute_trade_expectancy(pnls)
    avg_loss = float(expectancy_stats.get("avg_loss") or 0.0)
    scenarios = build_ratio_scenarios(avg_loss) if avg_loss > 0.0 else []

    return {
        "closed_trades": len(closed_rows),
        "expectancy": expectancy_stats,
        "profit_factor": compute_profit_factor(pnls),
        "payoff_ratio": compute_payoff_ratio(pnls),
        "friction": compute_friction_breakeven(fees, slip_costs),
        "drawdown": compute_max_drawdown(pnls, initial_equity=initial_equity),
        "breakeven_scenarios": scenarios,
        "risk_state": risk_row,
        "open_positions_count": open_positions_count,
        "intents_by_status": intents_by_status,
    }
