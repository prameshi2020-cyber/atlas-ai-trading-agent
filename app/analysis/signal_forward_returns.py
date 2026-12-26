"""Causal signal forward-return event study; read-only research, never execution."""
from __future__ import annotations
import argparse, json, math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import numpy as np
import pandas as pd
from app.analysis.atr_sensitivity import _build_features
from app.analysis.feed_regime_backtest import DEFAULT_DB, DEFAULT_SYMBOLS, load_closed_feed_candles
from app.analysis.strategy import StrategyEngine
from app.analysis.bootstrap_validation import build_validation_report

DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "reports" / "research"
DEFAULT_HORIZONS = (1, 3, 6, 12)
ROLLING_FOLDS = 5
ROLLING_WARMUP_BARS = 168  # seven days of 1h candles

def _trend(c: pd.DataFrame, i: int) -> str:
    if i < 59: return "UNKNOWN"
    x = c.close.iloc[i-59:i+1].to_numpy(dtype=float)
    close, sma20, sma50 = float(x[-1]), float(np.mean(x[-20:])), float(np.mean(x[-50:]))
    r20, slope = (close / float(x[-21])-1)*100, (close / float(x[-20])-1)*100
    if r20 >= 1.5 and slope > 0 and close > sma20 and sma20 >= sma50: return "BULLISH"
    if r20 <= -1.5 and slope < 0 and close < sma20 and sma20 <= sma50: return "BEARISH"
    if abs(r20) < 1.5 and abs(sma20/sma50-1) < .01: return "SIDEWAYS"
    return "MIXED"

def _returns(c: pd.DataFrame, i: int, h: int, side: str, fee_pct: float, slip_pct: float):
    op, cl = float(c.iloc[i+1].open), float(c.iloc[i+h].close)
    fee, slip = fee_pct/100, slip_pct/100
    if side == "BUY":
        en, ex = op*(1+slip), cl*(1-slip)
        gross = (cl/op-1)*100
        net = (ex/en-1-fee*(1+ex/en))*100
    else:
        en, ex = op*(1-slip), cl*(1+slip)
        gross = ((op-cl)/op)*100
        net = ((en-ex)/en-fee*(1+ex/en))*100
    return {"gross_return_pct": gross, "net_return_pct": net, "entry_price": op, "exit_price": cl}

def _metrics(events):
    if not events: return {"events":0,"win_rate_pct":None,"mean_net_return_pct":None,"median_net_return_pct":None,"mean_gross_return_pct":None,"profit_factor":None}
    n=np.array([e["net_return_pct"] for e in events],float); g=np.array([e["gross_return_pct"] for e in events],float)
    wins=n[n>0]; losses=n[n<0]
    return {"events":len(events),"win_rate_pct":round(float(np.mean(n>0)*100),3),
        "mean_net_return_pct":round(float(n.mean()),4),"median_net_return_pct":round(float(np.median(n)),4),
        "mean_gross_return_pct":round(float(g.mean()),4),
        "profit_factor":round(float(wins.sum()/abs(losses.sum())),4) if len(losses) and abs(losses.sum()) else None}

def _summarize(events):
    groups=defaultdict(list)
    for e in events: groups[(e["symbol"],e["side"])].append(e)
    selected=[]
    for group in groups.values():
        last_exit=-1
        for e in sorted(group,key=lambda x:x["decision_index"]):
            if e["decision_index"] > last_exit:
                selected.append(e); last_exit=e["exit_index"]
    return {"all_events":_metrics(events),"non_overlapping_events":_metrics(selected)}

def _group(events,key):
    groups=defaultdict(list)
    for e in events: groups[str(e[key])].append(e)
    return {k:_metrics(v) for k,v in sorted(groups.items())}

def _group_summaries(events, *keys):
    groups=defaultdict(list)
    for e in events:
        label=" | ".join(str(e.get(key, "UNKNOWN")) for key in keys)
        groups[label].append(e)
    return {k:_summarize(v) for k,v in sorted(groups.items())}

def _rolling_summary(events, folds=ROLLING_FOLDS):
    result=[]
    for fold in range(folds):
        rows=[e for e in events if e.get("oos_fold")==fold]
        summary=_summarize(rows)
        result.append({"fold":fold+1,"start":rows[0]["fold_start"] if rows else None,
            "end_inclusive":rows[0]["fold_end"] if rows else None,
            "all_events":summary["all_events"],"non_overlapping_events":summary["non_overlapping_events"],
            "by_side":_group(rows,"side"),"by_symbol":_group(rows,"symbol"),
            "by_regime":_group(rows,"regime") if rows and "regime" in rows[0] else {},
            "by_symbol_side":_group_summaries(rows,"symbol","side"),
            "by_symbol_regime":_group_summaries(rows,"symbol","regime") if rows and "regime" in rows[0] else {}})
    aggregate=_summarize(events)
    return {"method":"five contiguous chronological OOS windows after a 168-bar warm-up; outcomes must exit inside their own window",
        "folds":result,"aggregate_oos":aggregate["all_events"],
        "aggregate_non_overlapping_oos":aggregate["non_overlapping_events"],
        "by_side":_group(events,"side"),"by_symbol":_group(events,"symbol"),
        "by_regime":_group(events,"regime") if events and "regime" in events[0] else {},
        "by_symbol_side":_group_summaries(events,"symbol","side"),
        "by_symbol_regime":_group_summaries(events,"symbol","regime") if events and "regime" in events[0] else {}}

def run_event_study(*,db_path=DEFAULT_DB,symbols=DEFAULT_SYMBOLS,timeframe="1h",
                    horizons=DEFAULT_HORIZONS,fee_pct=.10,slippage_pct=.05,min_candles=120,now=None):
    if not symbols or min_candles<60 or not horizons or any(isinstance(h,bool) or h<1 for h in horizons) or len(set(horizons))!=len(horizons):
        raise ValueError("invalid symbols, minimum candle count, or horizons")
    if not math.isfinite(fee_pct) or fee_pct<0 or not math.isfinite(slippage_pct) or not 0<=slippage_pct<100:
        raise ValueError("invalid fee/slippage assumptions")
    generated=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    pairs=[]; aggregate={(h,v):[] for h in horizons for v in ("raw","regime_gated")}
    rolling_aggregate={(h,v):[] for h in horizons for v in ("raw","regime_gated")}
    for symbol in symbols:
        try:
            c, quality=load_closed_feed_candles(db_path,symbol.upper(),timeframe,now=generated)
            if len(c)<min_candles:
                pairs.append({"symbol":symbol.upper(),"status":"INSUFFICIENT_DATA","data":quality}); continue
            f=_build_features(c,fast_period=9,slow_period=21,atr_period=14); engine=StrategyEngine()
            events={(h,v):[] for h in horizons for v in ("raw","regime_gated")}
            rolling_events={(h,v):[] for h in horizons for v in ("raw","regime_gated")}
            fold_size=max(1,(len(c)-ROLLING_WARMUP_BARS)//ROLLING_FOLDS)
            counts={"BUY":0,"SELL":0,"HOLD":0}
            for i in range(59,len(c)-max(horizons)):
                row=f.iloc[i]
                cols=["rsi_14","macd_histogram","price_vs_ema21","price_vs_sma50","momentum_10","momentum_20"]
                if row[cols].isna().any(): continue
                sig=engine.generate_signal(symbol=symbol.upper(),features=f.iloc[:i+1])
                counts[sig.action]=counts.get(sig.action,0)+1
                if sig.action not in ("BUY","SELL"): continue
                regime=_trend(c,i)
                for h in horizons:
                    e={"symbol":symbol.upper(),"side":sig.action,"score":float(sig.score),
                       "confidence":float(sig.confidence),
                       "confidence_bucket":"0.60-0.69" if sig.confidence<.70 else "0.70-0.79" if sig.confidence<.80 else "0.80-0.89" if sig.confidence<.90 else "0.90-1.00",
                       "regime":regime,"decision_index":i,"entry_index":i+1,"exit_index":i+h,
                       "decision_at":c.iloc[i].timestamp.isoformat(),"entry_at":c.iloc[i+1].timestamp.isoformat(),
                       "exit_at":c.iloc[i+h].timestamp.isoformat(),**_returns(c,i,h,sig.action,fee_pct,slippage_pct)}
                    events[(h,"raw")].append(e); aggregate[(h,"raw")].append(e)
                    if i>=ROLLING_WARMUP_BARS:
                        fold=min(ROLLING_FOLDS-1,(i-ROLLING_WARMUP_BARS)//fold_size)
                        fold_start=ROLLING_WARMUP_BARS+fold*fold_size
                        fold_end=len(c) if fold==ROLLING_FOLDS-1 else min(len(c),fold_start+fold_size)
                        if i+h<fold_end:
                            e.update({"oos_fold":fold,"fold_start":c.iloc[fold_start].timestamp.isoformat(),
                                      "fold_end":c.iloc[fold_end-1].timestamp.isoformat()})
                            rolling_events[(h,"raw")].append(e); rolling_aggregate[(h,"raw")].append(e)
                    if (sig.action=="BUY" and regime=="BULLISH") or (sig.action=="SELL" and regime=="BEARISH"):
                        events[(h,"regime_gated")].append(e); aggregate[(h,"regime_gated")].append(e)
                        if "oos_fold" in e:
                            rolling_events[(h,"regime_gated")].append(e); rolling_aggregate[(h,"regime_gated")].append(e)
            hs={}
            for h in horizons:
                hs[str(h)]={}
                for v in ("raw","regime_gated"):
                    es=events[(h,v)]
                    hs[str(h)][v]={**_summarize(es),"by_side":_group(es,"side"),
                        "by_confidence":_group(es,"confidence_bucket"),"by_regime":_group(es,"regime"),
                        "rolling_oos":_rolling_summary(rolling_events[(h,v)])}
            pairs.append({"symbol":symbol.upper(),"status":"COMPLETE","data":quality,"signal_counts":counts,"horizons":hs})
        except Exception as exc:
            pairs.append({"symbol":symbol.upper(),"status":"FAILED","error":f"{type(exc).__name__}: {str(exc)[:240]}"})
    complete=sum(p["status"]=="COMPLETE" for p in pairs); failed=sum(p["status"]=="FAILED" for p in pairs)
    combined={str(h):{v:_summarize(aggregate[(h,v)]) for v in ("raw","regime_gated")} for h in horizons}
    statistical_validation=build_validation_report(rolling_aggregate,horizons)
    return {"schema_version":1,"generated_at":generated.isoformat(),"status":"HEALTHY" if complete==len(pairs) and not failed else "PARTIAL" if complete else "UNAVAILABLE",
      "source":"isolated public market_feed.sqlite (SQLite read-only)","timeframe":timeframe,"symbols":list(symbols),"horizons_bars":list(horizons),
      "assumptions":{"fee_pct_per_side":fee_pct,"slippage_pct_per_side":slippage_pct,"entry":"next candle open","exit":"close after horizon bars"},
      "summary":{"pairs_requested":len(pairs),"pairs_complete":complete,"pairs_insufficient_data":sum(p["status"]=="INSUFFICIENT_DATA" for p in pairs),"pairs_failed":failed},
      "combined":combined,"rolling_oos":{str(h):{v:_rolling_summary(rolling_aggregate[(h,v)]) for v in ("raw","regime_gated")} for h in horizons},"statistical_validation":statistical_validation,"pairs":pairs,
      "warnings":["Exploratory event study only; not a portfolio backtest, forecast, or evidence of future profitability.",
       "Signals use only information through each closed decision candle; entry is the next candle open.",
       "All-event windows overlap and observations are not independent; non-overlap sensitivity greedily selects chronological events per symbol and side for each horizon.",
       "Regime gate is causal: BUY only in BULLISH and SELL only in BEARISH. This is a diagnostic comparison, not a recommended filter.",
       "Confidence is the absolute heuristic strategy score, not a calibrated probability.",
       "Rolling OOS is a chronological diagnostic, not model training: five contiguous windows follow a seven-day warm-up; each event outcome must finish inside its own window, and no parameter tuning is performed.",
       "Fold-level event counts may be small; inspect symbol/side dispersion and do not infer statistical significance from this short history.",
       "Fees and slippage are fixed assumptions; actual costs may differ."],
      "trading_enabled":False,"execution_enabled":False}

def render_markdown(p):
    lines=["# ATLAS Signal Forward-Return Research Lab","",f"Generated: {p['generated_at']} | Status: {p['status']}","","Research only. No live execution. Source database is read-only.","",
      "## Combined results","","| Horizon | Variant | Events | Non-overlap | Win rate | Mean net | Median net | PF |","|--:|:--|--:|--:|--:|--:|--:|--:|"]
    for h,vs in p["combined"].items():
        for v,s in vs.items():
            a=s["all_events"]; n=s["non_overlapping_events"]
            fmt=lambda x:"—" if x is None else f"{x:.2f}%"
            lines.append(f"| {h}h | {v} | {a['events']} | {n['events']} | {fmt(a['win_rate_pct'])} | {fmt(a['mean_net_return_pct'])} | {fmt(a['median_net_return_pct'])} | {a['profit_factor'] if a['profit_factor'] is not None else '—'} |")
    lines += ["","## Rolling out-of-sample validation","",
      "Five chronological evaluation windows after a 168-hour warm-up. Events are counted only when their full outcome closes within the same window. No parameter fitting or selection is performed.",
      "", "| Horizon | Variant | Fold | Events | Non-overlap | Non-overlap mean net | BUY mean net | SELL mean net | Overall mean net | Win rate |",
      "|--:|:--|--:|--:|--:|--:|--:|--:|--:|--:|"]
    for h,variants in p.get("rolling_oos",{}).items():
        for variant,summary in variants.items():
            for fold in summary["folds"]:
                m=fold["all_events"]; n=fold["non_overlapping_events"]; buy=fold["by_side"].get("BUY",{}); sell=fold["by_side"].get("SELL",{})
                val=lambda x:"—" if x is None else f"{x:.3f}%"
                lines.append(f"| {h}h | {variant} | {fold['fold']} | {m['events']} | {n['events']} | {val(n['mean_net_return_pct'])} | {val(buy.get('mean_net_return_pct'))} | {val(sell.get('mean_net_return_pct'))} | {val(m['mean_net_return_pct'])} | {val(m['win_rate_pct'])} |")
            m=summary["aggregate_oos"]; n=summary["aggregate_non_overlapping_oos"]
            lines.append(f"| {h}h | {variant} | **All OOS** | **{m['events']}** | **{n['events']}** | **{val(n['mean_net_return_pct'])}** | — | — | **{val(m['mean_net_return_pct'])}** | **{val(m['win_rate_pct'])}** |")
    lines += ["","## OOS subgroup decomposition (base costs)","",
      "The following subgroup means use the five chronological OOS windows. Non-overlap is greedy per symbol and side; it is not a portfolio simulation.",
      "", "| Horizon | Variant | Symbol | Side | Non-overlap events | Mean net | PF |",
      "|--:|:--|:--|:--|--:|--:|--:|"]
    for h, variants in p.get("rolling_oos", {}).items():
        for variant, summary in variants.items():
            for label, stats in summary.get("by_symbol_side", {}).items():
                symbol, side = label.split(" | ", 1)
                m = stats["non_overlapping_events"]
                mean = "—" if m["mean_net_return_pct"] is None else f'{m["mean_net_return_pct"]:.4f}%'
                pf = "—" if m["profit_factor"] is None else m["profit_factor"]
                lines.append(f"| {h}h | {variant} | {symbol} | {side} | {m['events']} | {mean} | {pf} |")
    lines += ["", "### 12h fold-level subgroup stability", "",
      "| Variant | Fold | Symbol | Side | Non-overlap events | Mean net |",
      "|:--|--:|:--|:--|--:|--:|"]
    for variant, summary in p.get("rolling_oos", {}).get("12", {}).items():
        for fold in summary.get("folds", []):
            for label, stats in fold.get("by_symbol_side", {}).items():
                symbol, side = label.split(" | ", 1)
                m = stats["non_overlapping_events"]
                mean = "—" if m["mean_net_return_pct"] is None else f'{m["mean_net_return_pct"]:.4f}%'
                lines.append(f"| {variant} | {fold['fold']} | {symbol} | {side} | {m['events']} | {mean} |")
    lines += ["", "### 12h regime dispersion", "",
      "| Variant | Regime | OOS events | Mean net | PF |",
      "|:--|:--|--:|--:|--:|"]
    for variant, summary in p.get("rolling_oos", {}).get("12", {}).items():
        for regime, m in summary.get("by_regime", {}).items():
            mean = "—" if m["mean_net_return_pct"] is None else f'{m["mean_net_return_pct"]:.4f}%'
            pf = "—" if m["profit_factor"] is None else m["profit_factor"]
            lines.append(f"| {variant} | {regime} | {m['events']} | {mean} | {pf} |")
    validation=p.get("statistical_validation")
    if validation:
        lines += ["", "## Statistical validation: block bootstrap and multiple-testing control", "",
          f"Method: {validation['method']}. Block length: {validation['block_hours']} hours; replicates: {validation['bootstrap_replicates']}.",
          f"Confirmatory family: {validation['hypothesis_family']}.",
          "Intervals are event-weighted percentile 95% bootstrap intervals, not portfolio-return intervals. Regime splits are descriptive and excluded from the confirmatory family.",
          "", "| Horizon | Variant | Symbol | Side | N non-overlap | Mean net | 95% CI | Positive folds | Raw p | Holm p |",
          "|--:|:--|:--|:--|--:|--:|:--|--:|--:|--:|"]
        for row in validation["comparisons"]:
            lines.append(f"| {row['horizon_hours']}h | {row['variant']} | {row['symbol']} | {row['side']} | {row['events_non_overlapping']} | {row['mean_net_return_pct']:.4f}% | [{row['ci95_low_pct']:.4f}%, {row['ci95_high_pct']:.4f}%] | {row['positive_folds']}/{row['folds_with_events']} | {row['p_positive_raw']:.4f} | {row['p_positive_holm']:.4f} |")
        lines += ["", "### Descriptive regime bootstrap (not multiplicity-adjusted)", "",
          "| Horizon | Variant | Regime | N non-overlap | Mean net | 95% CI |",
          "|--:|:--|:--|--:|--:|:--|"]
        for row in validation["descriptive_regime_splits"]:
            lines.append(f"| {row['horizon_hours']}h | {row['variant']} | {row['regime']} | {row['events_non_overlapping']} | {row['mean_net_return_pct']:.4f}% | [{row['ci95_low_pct']:.4f}%, {row['ci95_high_pct']:.4f}%] |")
        sensitivity = validation.get("block_length_sensitivity", {})
        if sensitivity:
            lines += ["", "### Block-length sensitivity (robustness only)", "",
              f"Selected horizon: {sensitivity['horizon_hours']}h. The primary confirmatory analysis remains {sensitivity['primary_block_hours']}h; alternate lengths are robustness checks only and are not added to the Holm family.",
              "", "| Block hours | Variant | Symbol | Side | N | Mean net | 95% CI |",
              "|--:|:--|:--|:--|--:|--:|:--|"]
            for row in sensitivity["checks"]:
                lines.append(f"| {row['block_hours']} | {row['variant']} | {row['symbol']} | {row['side']} | {row['events_non_overlapping']} | {row['mean_net_return_pct']:.4f}% | [{row['ci95_low_pct']:.4f}%, {row['ci95_high_pct']:.4f}%] |")
    lines += ["","## Per-symbol results",""]
    for pair in p["pairs"]:
        lines.append(f"### {pair['symbol']} — {pair['status']}")
        if pair["status"]!="COMPLETE":
            lines.append(f"- {pair.get('error',pair.get('data',{}).get('data_quality','Insufficient data'))}"); continue
        lines.append(f"- Closed candles: {pair['data']['rows_closed']}; BUY: {pair['signal_counts'].get('BUY',0)}; SELL: {pair['signal_counts'].get('SELL',0)}.")
        lines += ["| Horizon | Variant | Events | Win rate | Mean net | Median net |","|--:|:--|--:|--:|--:|--:|"]
        for h,vs in pair["horizons"].items():
            for v,s in vs.items():
                m=s["all_events"]; lines.append(f"| {h}h | {v} | {m['events']} | {m['win_rate_pct'] if m['win_rate_pct'] is not None else '—'} | {m['mean_net_return_pct'] if m['mean_net_return_pct'] is not None else '—'} | {m['median_net_return_pct'] if m['median_net_return_pct'] is not None else '—'} |")
    lines += ["","## Limitations",*[f"- {w}" for w in p["warnings"]],""]
    return "\n".join(lines)

def write_report(p,output_dir=DEFAULT_OUTPUT):
    d=Path(output_dir); d.mkdir(parents=True,exist_ok=True)
    jp=d/"signal_forward_returns_latest.json"; mp=d/"signal_forward_returns_latest.md"
    jp.write_text(json.dumps(p,indent=2,ensure_ascii=False,allow_nan=False)+"\n",encoding="utf-8")
    mp.write_text(render_markdown(p),encoding="utf-8"); return jp,mp

def main(argv=None):
    ap=argparse.ArgumentParser(description="Causal signal forward-return event study (research only)")
    ap.add_argument("--db",default=str(DEFAULT_DB)); ap.add_argument("--symbols",default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--timeframe",default="1h"); ap.add_argument("--horizons",default=",".join(map(str,DEFAULT_HORIZONS)))
    ap.add_argument("--fee-pct",type=float,default=.10); ap.add_argument("--slippage-pct",type=float,default=.05)
    ap.add_argument("--output-dir",default=str(DEFAULT_OUTPUT)); a=ap.parse_args(argv)
    p=run_event_study(db_path=a.db,symbols=tuple(x.strip().upper() for x in a.symbols.split(",") if x.strip()),
      timeframe=a.timeframe,horizons=tuple(int(x) for x in a.horizons.split(",") if x.strip()),
      fee_pct=a.fee_pct,slippage_pct=a.slippage_pct)
    jp,mp=write_report(p,a.output_dir)
    print(json.dumps({"status":p["status"],"summary":p["summary"],"combined":p["combined"],
      "json_report":str(jp),"markdown_report":str(mp),"execution_enabled":False},indent=2,ensure_ascii=False))
    return 0 if p["summary"]["pairs_failed"]==0 else 1

if __name__=="__main__": raise SystemExit(main())
