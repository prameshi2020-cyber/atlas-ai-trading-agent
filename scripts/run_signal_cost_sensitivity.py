"""Predeclared transaction-cost stress test for ATLAS signal forward returns."""
from __future__ import annotations
import json
from datetime import datetime, timezone
from pathlib import Path
from app.analysis.signal_forward_returns import run_event_study

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports" / "research"
SCENARIOS = (
    {"name": "base", "fee_pct": 0.10, "slippage_pct": 0.05},
    {"name": "2x_cost", "fee_pct": 0.20, "slippage_pct": 0.10},
    {"name": "3x_cost", "fee_pct": 0.30, "slippage_pct": 0.15},
)

def _get(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return {}
        d = d.get(k, {})
    return d if isinstance(d, dict) else {}

def build_report():
    runs = {}
    for s in SCENARIOS:
        p = run_event_study(fee_pct=s["fee_pct"], slippage_pct=s["slippage_pct"])
        if p["status"] != "HEALTHY":
            raise RuntimeError(f"Scenario {s['name']} incomplete: {p['status']} {p['summary']}")
        runs[s["name"]] = p
    horizons = {}
    for h in ("1", "3", "6", "12"):
        horizons[h] = {}
        for variant in ("raw", "regime_gated"):
            rows = {}
            for s in SCENARIOS:
                name=s["name"]; p=runs[name]
                summary=_get(p,"rolling_oos",h,variant)
                folds=summary.get("folds",[])
                fold_means=[f.get("non_overlapping_events",{}).get("mean_net_return_pct") for f in folds]
                valid=[x for x in fold_means if x is not None]
                rows[name] = {
                    "fee_pct_per_side":s["fee_pct"],"slippage_pct_per_side":s["slippage_pct"],
                    "all_oos":summary.get("aggregate_oos",{}),
                    "non_overlapping_oos":summary.get("aggregate_non_overlapping_oos",{}),
                    "positive_folds":sum(x>0 for x in valid),"folds_with_data":len(valid),
                    "fold_non_overlapping_mean_net_pct":fold_means,
                    "by_side":summary.get("by_side",{}),"by_symbol":summary.get("by_symbol",{}),
                }
            horizons[h][variant]=rows
    per_symbol={}
    for symbol in ("BTCUSDT","ETHUSDT","SOLUSDT"):
        per_symbol[symbol]={}
        for h in ("1","3","6","12"):
            per_symbol[symbol][h]={}
            for variant in ("raw","regime_gated"):
                per_symbol[symbol][h][variant]={}
                for s in SCENARIOS:
                    p=runs[s["name"]]
                    pair=next(x for x in p["pairs"] if x["symbol"]==symbol)
                    per_symbol[symbol][h][variant][s["name"]]=_get(pair,"horizons",h,variant,"rolling_oos")
    return {
        "generated_at":datetime.now(timezone.utc).isoformat(),
        "status":"HEALTHY",
        "method":"Same causal signals and candle history replayed with fixed per-side fee/slippage assumptions; no parameter tuning. Five chronological OOS folds after 168h warm-up; outcomes must close within each fold.",
        "scenarios":list(SCENARIOS),
        "horizons":horizons,
        "per_symbol":per_symbol,
        "warnings":[
            "This is an event-study cost sensitivity, not a portfolio backtest or a forecast.",
            "The same market events are reused across cost scenarios; the scenarios are not independent samples.",
            "Non-overlapping event selection is greedy per symbol and side, not a multi-asset portfolio.",
            "No strategy, risk, broker, order, or execution settings were changed.",
        ],
        "trading_enabled":False,"execution_enabled":False,
    }

def render(p):
    lines=["# ATLAS Signal Cost Sensitivity & Stability","",
      f"Generated: {p['generated_at']} | {p['status']}","",
      "Research only. Fixed signal stream; transaction-cost assumptions are varied, not optimized.","",
      "## Rolling OOS cost stress","",
      "| Horizon | Variant | Cost case | Non-overlap events | Mean net | Win rate | PF | Positive folds | Fold means |",
      "|--:|:--|:--|--:|--:|--:|--:|--:|:--|"]
    for h,vs in p["horizons"].items():
        for variant,cases in vs.items():
            for case,d in cases.items():
                m=d["non_overlapping_oos"]
                fm=", ".join("—" if x is None else f"{x:.3f}%" for x in d["fold_non_overlapping_mean_net_pct"])
                val=lambda x:"—" if x is None else f"{x:.4f}%"
                lines.append(f"| {h}h | {variant} | {case} | {m.get('events',0)} | {val(m.get('mean_net_return_pct'))} | {val(m.get('win_rate_pct'))} | {m.get('profit_factor','—')} | {d['positive_folds']}/{d['folds_with_data']} | {fm} |")
    lines += ["","## 12h symbol and direction dispersion","",
      "| Symbol | Variant | Cost case | BUY mean net | SELL mean net | OOS non-overlap mean net | Positive folds |",
      "|:--|:--|:--|--:|--:|--:|--:|"]
    for symbol,hs in p["per_symbol"].items():
        for variant in ("raw","regime_gated"):
            for case in ("base","2x_cost","3x_cost"):
                d=hs["12"][variant][case]
                sides=d.get("by_side",{})
                m=d.get("aggregate_non_overlapping_oos",{})
                buy=sides.get("BUY",{}).get("mean_net_return_pct")
                sell=sides.get("SELL",{}).get("mean_net_return_pct")
                val=lambda x:"—" if x is None else f"{x:.4f}%"
                foldvals=[f.get("non_overlapping_events",{}).get("mean_net_return_pct") for f in d.get("folds",[])]
                valid=[x for x in foldvals if x is not None]
                lines.append(f"| {symbol} | {variant} | {case} | {val(buy)} | {val(sell)} | {val(m.get('mean_net_return_pct'))} | {sum(x>0 for x in valid)}/{len(valid)} |")
    lines += ["","## Interpretation guardrails",*[f"- {x}" for x in p["warnings"]],""]
    return "\n".join(lines)

def main():
    p=build_report(); OUT.mkdir(parents=True,exist_ok=True)
    (OUT/"signal_cost_sensitivity_latest.json").write_text(json.dumps(p,indent=2,ensure_ascii=False,allow_nan=False)+"\n",encoding="utf-8")
    (OUT/"signal_cost_sensitivity_latest.md").write_text(render(p),encoding="utf-8")
    print(json.dumps({"status":p["status"],"report":"reports/research/signal_cost_sensitivity_latest.md","horizons":p["horizons"]["12"],"execution_enabled":False},indent=2,ensure_ascii=False))
if __name__=="__main__":
    main()
