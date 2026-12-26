from __future__ import annotations
import json
from datetime import datetime
from pathlib import Path
import numpy as np
import pandas as pd

from app.analysis.portfolio_simulator import PortfolioConfig, PortfolioSimulator, load_feature_frames
from app.analysis.strategy import StrategyEngine
from app.market.funding_history import load_funding_history

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "reports" / "research" / "portfolio_simulator_latest.json"
OUT = ROOT / "reports" / "research" / "entry_filter_experiments_latest.json"
MD = ROOT / "reports" / "research" / "entry_filter_experiments_latest.md"

class ResearchFilter:
    def __init__(self, mode):
        self.base = StrategyEngine()
        self.mode = mode
    def generate_signal(self, symbol, features):
        signal = self.base.generate_signal(symbol, features)
        row = features.iloc[-1]
        rsi = float(row["rsi_14"])
        atr_pct = float(row["atr_14"] / row["close"] * 100)
        reject = False
        reasons = []
        if self.mode in ("rsi_exhaustion_guard", "combined_guard"):
            if signal.action == "BUY" and rsi > 70:
                reject = True; reasons.append("long_overbought")
            if signal.action == "SELL" and rsi < 30:
                reject = True; reasons.append("short_oversold")
        if self.mode in ("atr_volatility_cap", "combined_guard") and atr_pct > 2.5:
            reject = True; reasons.append("atr_pct_above_2_5")
        if reject:
            signal.action = "HOLD"
            signal.reasons = list(signal.reasons) + ["RESEARCH_FILTER:" + ",".join(reasons)]
        return signal

def run_variant(name, frames, cfg, funding, folds):
    mode = None if name in ("baseline", "without_SOL") else name
    selected = {k:v for k,v in frames.items() if not (name == "without_SOL" and k == "SOLUSDT")}
    def run(start=None, end=None):
        sim = PortfolioSimulator(cfg)
        if mode:
            sim.strategy = ResearchFilter(mode)
        return sim.run(selected, timeframe="1h", trade_start=start, trade_end=end, funding_rates=funding)
    full = run()
    fold_results = []
    for fold in folds:
        result = run(fold["oos_start"], fold["oos_end"])
        fold_results.append({
            "fold": fold["fold"], "oos_start": fold["oos_start"], "oos_end": fold["oos_end"],
            "metrics": result["metrics"],
        })
    returns = [x["metrics"]["total_return_pct"] for x in fold_results]
    return {
        "full_sample": full["metrics"],
        "walk_forward": {
            "folds": fold_results,
            "median_oos_return_pct": float(np.median(returns)),
            "positive_folds": sum(x > 0 for x in returns),
            "total_oos_trades": sum(x["metrics"]["total_trades"] for x in fold_results),
        },
        "research_only": True, "execution_enabled": False,
    }

def main():
    source = json.loads(SOURCE.read_text(encoding="utf-8"))
    symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    frames, quality = load_feature_frames(symbols=symbols, timeframe="1h")
    funding, funding_quality = load_funding_history(ROOT / "data" / "derivatives" / "funding_history.sqlite", symbols)
    s = source["settings"]
    cfg = PortfolioConfig(
        initial_capital=s["initial_capital"], risk_per_trade=s["risk_per_trade"],
        max_positions=s["max_positions"], max_position_pct=s["max_position_pct"],
        max_total_exposure_pct=s["max_total_exposure_pct"], daily_loss_limit_pct=s["daily_loss_limit_pct"],
        max_drawdown_pct=s["max_drawdown_pct"], fee_pct_per_side=s["fee_pct_per_side"],
        slippage_pct_per_side=s["slippage_pct_per_side"], stop_loss_atr=s["stop_loss_atr"],
        take_profit_atr=s["take_profit_atr"], regime_aware=s["regime_aware"],
        correlation_aware_sizing=False, correlation_lookback=s.get("correlation_lookback", 60))
    folds = source["walk_forward"]["folds"]
    variants = ["baseline", "rsi_exhaustion_guard", "atr_volatility_cap", "combined_guard", "without_SOL"]
    results = {name: run_variant(name, frames, cfg, funding, folds) for name in variants}
    base = results["baseline"]
    comparison = {}
    for name, result in results.items():
        comparison[name] = {
            "full_return_delta_pp": round(result["full_sample"]["total_return_pct"] - base["full_sample"]["total_return_pct"], 6),
            "full_drawdown_delta_pp": round(result["full_sample"]["max_drawdown_pct"] - base["full_sample"]["max_drawdown_pct"], 6),
            "oos_median_return_delta_pp": round(result["walk_forward"]["median_oos_return_pct"] - base["walk_forward"]["median_oos_return_pct"], 6),
            "oos_trade_delta": result["walk_forward"]["total_oos_trades"] - base["walk_forward"]["total_oos_trades"],
        }
    payload = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "source_report_generated_at": source["generated_at"],
        "method": "A/B research-only filters using only the previous closed 1h candle; identical capital, fees, slippage, funding, risk, and OOS windows.",
        "status": "HEALTHY",
        "variants": results,
        "comparison_vs_baseline": comparison,
        "filters": {
            "rsi_exhaustion_guard": "Reject BUY when prior RSI > 70 and SELL when prior RSI < 30.",
            "atr_volatility_cap": "Reject all entries when prior ATR/close > 2.5%.",
            "combined_guard": "Apply both prior-candle rules.",
            "without_SOL": "Same baseline strategy and risk settings, but remove SOLUSDT from the universe.",
        },
        "data_quality": quality, "funding_quality": funding_quality,
        "trading_enabled": False, "execution_enabled": False,
        "warning": "These are exploratory comparisons on the same limited history. Do not select or deploy a filter from this sample alone; extend the untouched forward sample before any adoption.",
    }
    OUT.write_text(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    lines = [
        "# ATLAS Entry Filter Experiments", "",
        f"Generated: {payload['generated_at']} | Status: {payload['status']}", "",
        "> Research only. No baseline strategy or production setting was modified.", "",
        "## Variant comparison", "",
        "| Variant | Full return | Full max DD | OOS median return | Positive folds | OOS trades |",
        "|:--|--:|--:|--:|--:|--:|",
    ]
    for name, result in results.items():
        m = result["full_sample"]; wf = result["walk_forward"]
        lines.append(f"| {name} | {m['total_return_pct']}% | {m['max_drawdown_pct']}% | {wf['median_oos_return_pct']:.4f}% | {wf['positive_folds']}/3 | {wf['total_oos_trades']} |")
    for name, result in results.items():
        lines += ["", f"## {name}", "", "| Fold | Return | Max DD | Trades | Win rate | Profit factor |", "|--:|--:|--:|--:|--:|--:|"]
        for fold in result["walk_forward"]["folds"]:
            m = fold["metrics"]
            lines.append(f"| {fold['fold']} | {m['total_return_pct']}% | {m['max_drawdown_pct']}% | {m['total_trades']} | {m['win_rate_pct']}% | {m['profit_factor']} |")
    lines += ["", "## Filter definitions", *[f"- **{k}:** {v}" for k,v in payload["filters"].items()], "", payload["warning"], ""]
    MD.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({
        "status": payload["status"],
        "variants": {
            name: {
                "full_return_pct": r["full_sample"]["total_return_pct"],
                "full_max_dd_pct": r["full_sample"]["max_drawdown_pct"],
                "full_trades": r["full_sample"]["total_trades"],
                "oos_median_return_pct": r["walk_forward"]["median_oos_return_pct"],
                "positive_folds": r["walk_forward"]["positive_folds"],
                "oos_trades": r["walk_forward"]["total_oos_trades"],
                "fold_returns": [x["metrics"]["total_return_pct"] for x in r["walk_forward"]["folds"]],
            } for name,r in results.items()
        },
        "reports": [str(OUT), str(MD)]
    }, indent=2, ensure_ascii=False))

if __name__ == "__main__":
    main()
