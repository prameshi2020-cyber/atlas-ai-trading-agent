from __future__ import annotations
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
import pandas as pd

from app.analysis.portfolio_simulator import (
    DEFAULT_SYMBOLS, PortfolioConfig, PortfolioSimulator, load_feature_frames
)
from app.market.funding_history import load_funding_history

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "reports" / "research" / "portfolio_simulator_latest.json"
OUT_JSON = ROOT / "reports" / "research" / "trade_diagnostics_latest.json"
OUT_MD = ROOT / "reports" / "research" / "trade_diagnostics_latest.md"

def summarize(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[str(row.get(key) or "UNKNOWN")].append(row)
    result = {}
    for name, items in sorted(groups.items()):
        pnls = [float(x["net_pnl"]) for x in items]
        wins = [x for x in pnls if x > 0]
        losses = [x for x in pnls if x < 0]
        gross_win, gross_loss = sum(wins), abs(sum(losses))
        result[name] = {
            "trades": len(items),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": round(100 * len(wins) / len(items), 2),
            "net_pnl_usd": round(sum(pnls), 4),
            "avg_net_pnl_usd": round(sum(pnls) / len(pnls), 4),
            "profit_factor": round(gross_win / gross_loss, 4) if gross_loss else None,
            "fees_usd": round(sum(float(x["fees"]) for x in items), 4),
            "funding_paid_usd": round(sum(float(x["funding_paid"]) for x in items), 4),
            "avg_return_on_entry_pct": round(sum(float(x["return_on_entry_pct"]) for x in items) / len(items), 4),
        }
    return result

def enrich(trade, fold):
    row = dict(trade)
    row["fold"] = fold
    row["holding_hours"] = round(
        (pd.Timestamp(row["exit_time"]) - pd.Timestamp(row["entry_time"])).total_seconds() / 3600, 3
    )
    row["fees_pct_of_entry_notional"] = round(
        100 * float(row["fees"]) / max(float(row["entry_notional"]), 1e-12), 5
    )
    return row

def main():
    source = json.loads(REPORT.read_text(encoding="utf-8"))
    symbols = tuple(source.get("settings", {}).get("symbols", DEFAULT_SYMBOLS))
    frames, quality = load_feature_frames(symbols=symbols, timeframe="1h")
    funding, funding_quality = load_funding_history(
        ROOT / "data" / "derivatives" / "funding_history.sqlite", symbols
    )
    # Reconstruct the exact simulator configuration from the saved baseline report.
    settings = source["settings"]
    cfg = PortfolioConfig(
        initial_capital=float(settings["initial_capital"]),
        risk_per_trade=float(settings["risk_per_trade"]),
        max_positions=int(settings["max_positions"]),
        max_position_pct=float(settings["max_position_pct"]),
        max_total_exposure_pct=float(settings["max_total_exposure_pct"]),
        daily_loss_limit_pct=float(settings["daily_loss_limit_pct"]),
        max_drawdown_pct=float(settings["max_drawdown_pct"]),
        fee_pct_per_side=float(settings["fee_pct_per_side"]),
        slippage_pct_per_side=float(settings["slippage_pct_per_side"]),
        stop_loss_atr=float(settings["stop_loss_atr"]),
        take_profit_atr=float(settings["take_profit_atr"]),
        regime_aware=bool(settings["regime_aware"]),
        correlation_aware_sizing=False,
        correlation_lookback=int(settings.get("correlation_lookback", 60)),
    )
    boundaries = source["walk_forward"]["folds"]
    all_rows = []
    fold_metrics = []
    for fold in boundaries:
        result = PortfolioSimulator(cfg).run(
            frames, timeframe="1h",
            trade_start=fold["oos_start"], trade_end=fold["oos_end"],
            funding_rates=funding,
        )
        rows = [enrich(t, int(fold["fold"])) for t in result["trades"]]
        all_rows.extend(rows)
        fold_metrics.append({
            "fold": int(fold["fold"]),
            "oos_start": fold["oos_start"],
            "oos_end": fold["oos_end"],
            "metrics": result["metrics"],
            "by_symbol": summarize(rows, "symbol"),
            "by_side": summarize(rows, "side"),
            "by_regime": summarize(rows, "decision_regime"),
            "by_exit_reason": summarize(rows, "exit_reason"),
        })

    # Reconcile the reconstructed fold totals against the published fold metrics.
    reconciliation = []
    for expected, actual in zip(boundaries, fold_metrics):
        em = expected["metrics"]
        am = actual["metrics"]
        reconciliation.append({
            "fold": actual["fold"],
            "trades_match": int(em["total_trades"]) == int(am["total_trades"]),
            "expected_trades": int(em["total_trades"]),
            "recomputed_trades": int(am["total_trades"]),
            "return_delta_pct_points": round(float(am["total_return_pct"]) - float(em["total_return_pct"]), 8),
            "max_drawdown_delta_pct_points": round(float(am["max_drawdown_pct"]) - float(em["max_drawdown_pct"]), 8),
        })

    payload = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "status": "HEALTHY" if all(x["trades_match"] and abs(x["return_delta_pct_points"]) < 1e-5 for x in reconciliation) else "RECONCILIATION_REQUIRED",
        "source_report_generated_at": source.get("generated_at"),
        "method": "Re-run each saved chronological OOS window with the same baseline config and funding; group realized trades by symbol, side, entry regime, exit reason, and holding time.",
        "reconciliation": reconciliation,
        "folds": fold_metrics,
        "all_oos_trades": len(all_rows),
        "oos_by_symbol": summarize(all_rows, "symbol"),
        "oos_by_side": summarize(all_rows, "side"),
        "oos_by_regime": summarize(all_rows, "decision_regime"),
        "oos_by_exit_reason": summarize(all_rows, "exit_reason"),
        "holding_hours": {
            "mean": round(sum(x["holding_hours"] for x in all_rows) / len(all_rows), 4) if all_rows else None,
            "median": round(float(pd.Series([x["holding_hours"] for x in all_rows]).median()), 4) if all_rows else None,
            "max": max((x["holding_hours"] for x in all_rows), default=None),
        },
        "data_quality": quality,
        "funding_quality": funding_quality,
        "trading_enabled": False,
        "execution_enabled": False,
        "limitations": [
            "This is attribution of the existing baseline strategy, not a strategy optimization.",
            "Entry regime is the classifier label at decision time; it is not proof that the regime caused the outcome.",
            "Three short OOS windows are a small sample and should not be treated as statistically conclusive.",
        ],
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    lines = [
        "# ATLAS Walk-Forward Trade Diagnostics", "",
        f"Generated: {payload['generated_at']} | Status: {payload['status']}", "",
        "> Research-only attribution. No strategy, risk, or execution settings changed.", "",
        "## Reconciliation", "",
        "| Fold | Expected trades | Recomputed trades | Return delta (pp) | DD delta (pp) |",
        "|--:|--:|--:|--:|--:|",
    ]
    for x in reconciliation:
        lines.append(f"| {x['fold']} | {x['expected_trades']} | {x['recomputed_trades']} | {x['return_delta_pct_points']} | {x['max_drawdown_delta_pct_points']} |")
    for title, key in [
        ("All OOS trades by symbol", "oos_by_symbol"),
        ("All OOS trades by side", "oos_by_side"),
        ("All OOS trades by entry regime", "oos_by_regime"),
        ("All OOS trades by exit reason", "oos_by_exit_reason"),
    ]:
        lines += ["", f"## {title}", "", "| Group | Trades | Win rate | Net PnL USD | Avg PnL USD | PF | Fees USD | Funding paid USD |", "|:--|--:|--:|--:|--:|--:|--:|--:|"]
        for name, m in payload[key].items():
            lines.append(f"| {name} | {m['trades']} | {m['win_rate_pct']}% | {m['net_pnl_usd']} | {m['avg_net_pnl_usd']} | {m['profit_factor']} | {m['fees_usd']} | {m['funding_paid_usd']} |")
    for fold in fold_metrics:
        lines += ["", f"## Fold {fold['fold']} detail", "", f"Window: {fold['oos_start']} to {fold['oos_end']}", "",
                  f"Return: {fold['metrics']['total_return_pct']}% | Max DD: {fold['metrics']['max_drawdown_pct']}% | Trades: {fold['metrics']['total_trades']} | Win rate: {fold['metrics']['win_rate_pct']}% | PF: {fold['metrics']['profit_factor']}", ""]
        for label, key in [("Symbol", "by_symbol"), ("Side", "by_side"), ("Regime", "by_regime"), ("Exit reason", "by_exit_reason")]:
            lines += [f"### {label}", "", "| Group | Trades | Win rate | Net PnL USD | PF |", "|:--|--:|--:|--:|--:|"]
            for name, m in fold[key].items():
                lines.append(f"| {name} | {m['trades']} | {m['win_rate_pct']}% | {m['net_pnl_usd']} | {m['profit_factor']} |")
    lines += ["", "## Holding time", "", json.dumps(payload["holding_hours"], indent=2), "",
              "## Limitations", *[f"- {x}" for x in payload["limitations"]], ""]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({
        "status": payload["status"],
        "all_oos_trades": payload["all_oos_trades"],
        "reconciliation": reconciliation,
        "by_symbol": payload["oos_by_symbol"],
        "by_side": payload["oos_by_side"],
        "by_regime": payload["oos_by_regime"],
        "by_exit_reason": payload["oos_by_exit_reason"],
        "holding_hours": payload["holding_hours"],
        "reports": [str(OUT_JSON), str(OUT_MD)],
    }, indent=2, ensure_ascii=False))

if __name__ == "__main__":
    main()
