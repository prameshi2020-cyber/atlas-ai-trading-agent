from __future__ import annotations
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
import pandas as pd

from app.analysis.portfolio_simulator import PortfolioConfig, PortfolioSimulator, load_feature_frames
from app.analysis.strategy import StrategyEngine
from app.market.funding_history import load_funding_history

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "reports" / "research" / "portfolio_simulator_latest.json"
OUT = ROOT / "reports" / "research" / "entry_quality_latest.json"
MD = ROOT / "reports" / "research" / "entry_quality_latest.md"

def group(rows, field):
    buckets = defaultdict(list)
    for r in rows:
        buckets[str(r.get(field, "UNKNOWN"))].append(r)
    out = {}
    for key, items in sorted(buckets.items()):
        pnl = [float(x["net_pnl"]) for x in items]
        wins = [x for x in pnl if x > 0]
        losses = [x for x in pnl if x < 0]
        gw, gl = sum(wins), abs(sum(losses))
        out[key] = {
            "trades": len(items), "wins": len(wins),
            "win_rate_pct": round(100 * len(wins) / len(items), 2),
            "net_pnl_usd": round(sum(pnl), 4),
            "avg_net_pnl_usd": round(sum(pnl) / len(pnl), 4),
            "profit_factor": round(gw / gl, 4) if gl else None,
            "fees_usd": round(sum(float(x["fees"]) for x in items), 4),
            "gross_pnl_usd": round(sum(float(x["gross_pnl"]) for x in items), 4),
        }
    return out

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
    strategy = StrategyEngine()
    indexed = {sym: frame.copy().assign(timestamp=pd.to_datetime(frame.timestamp, utc=True)).set_index("timestamp") for sym, frame in frames.items()}
    rows = []
    for fold in source["walk_forward"]["folds"]:
        result = PortfolioSimulator(cfg).run(
            frames, timeframe="1h", trade_start=fold["oos_start"],
            trade_end=fold["oos_end"], funding_rates=funding)
        for t in result["trades"]:
            entry = pd.Timestamp(t["entry_time"])
            decision = entry - pd.Timedelta(hours=1)
            f = indexed[t["symbol"]]
            if decision not in f.index:
                continue
            hist = f.loc[:decision].reset_index(drop=True)
            signal = strategy.generate_signal(t["symbol"], hist)
            prev = f.loc[decision]
            bar = f.loc[entry] if entry in f.index else None
            atr = float(prev["atr_14"])
            r = dict(t)
            r["signal_key"] = f"{t['side']} {signal.score:+.2f}"
            r.update({
                "fold": int(fold["fold"]),
                "signal_score": float(signal.score),
                "signal_confidence": float(signal.confidence),
                "signal_reasons": list(signal.reasons),
                "rsi_14": float(prev["rsi_14"]),
                "ema_spread_pct": float((prev["ema_9"] - prev["ema_21"]) / prev["close"] * 100),
                "price_vs_ema21_pct": float(prev["price_vs_ema21"]),
                "price_vs_sma50_pct": float(prev["price_vs_sma50"]),
                "macd_histogram": float(prev["macd_histogram"]),
                "momentum_10": float(prev["momentum_10"]),
                "momentum_20": float(prev["momentum_20"]),
                "atr_pct": float(atr / prev["close"] * 100),
                "entry_bar_range_atr": float((bar["high"] - bar["low"]) / atr) if bar is not None else None,
                "entry_bar_body_atr": float((bar["close"] - bar["open"]) / atr) if bar is not None else None,
                "entry_score_band": "0.60-0.69" if signal.confidence < 0.70 else "0.70-0.79" if signal.confidence < 0.80 else "0.80-0.89" if signal.confidence < 0.90 else "0.90-1.00",
                "rsi_band": "<30" if prev["rsi_14"] < 30 else "30-50" if prev["rsi_14"] < 50 else "50-70" if prev["rsi_14"] <= 70 else ">70",
                "entry_bar_range_band": "unknown" if bar is None else "<1 ATR" if (bar["high"]-bar["low"])/atr < 1 else "1-2 ATR" if (bar["high"]-bar["low"])/atr < 2 else ">=2 ATR",
            })
            rows.append(r)

    gross = sum(float(x["gross_pnl"]) for x in rows)
    fees = sum(float(x["fees"]) for x in rows)
    funding_paid = sum(float(x["funding_paid"]) for x in rows)
    net = sum(float(x["net_pnl"]) for x in rows)
    net_wins = [float(x["net_pnl"]) for x in rows if float(x["net_pnl"]) > 0]
    net_losses = [float(x["net_pnl"]) for x in rows if float(x["net_pnl"]) < 0]
    gross_wins = [float(x["gross_pnl"]) for x in rows if float(x["gross_pnl"]) > 0]
    gross_losses = [float(x["gross_pnl"]) for x in rows if float(x["gross_pnl"]) < 0]
    avg_net_win = sum(net_wins) / len(net_wins) if net_wins else None
    avg_net_loss = sum(net_losses) / len(net_losses) if net_losses else None
    avg_gross_win = sum(gross_wins) / len(gross_wins) if gross_wins else None
    avg_gross_loss = sum(gross_losses) / len(gross_losses) if gross_losses else None
    payload = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "status": "HEALTHY" if len(rows) == sum(x["metrics"]["total_trades"] for x in source["walk_forward"]["folds"]) else "RECONCILIATION_REQUIRED",
        "source_report_generated_at": source["generated_at"],
        "method": "Each saved OOS fold rerun; signal score and indicators sampled strictly at the previous closed 1h candle; entry-candle range is measured separately.",
        "trade_count": len(rows),
        "pnl_bridge": {"gross_pnl_usd": round(gross, 4), "fees_usd": round(fees, 4), "funding_paid_usd": round(funding_paid, 4), "net_pnl_usd": round(net, 4), "fees_as_pct_of_abs_net_loss": round(fees / abs(net) * 100, 2) if net < 0 else None},
        "by_symbol": group(rows, "symbol"),
        "by_side": group(rows, "side"),
        "by_signal_score": group(rows, "entry_score_band"),
        "by_signal_score_exact": group(rows, "signal_key"),
        "expectancy_diagnostics": {
            "wins": len(net_wins), "losses": len(net_losses),
            "actual_win_rate_pct": round(100 * len(net_wins) / len(rows), 2) if rows else None,
            "average_net_win_usd": round(avg_net_win, 4) if avg_net_win is not None else None,
            "average_net_loss_usd": round(avg_net_loss, 4) if avg_net_loss is not None else None,
            "net_break_even_win_rate_pct": round(-avg_net_loss / (avg_net_win - avg_net_loss) * 100, 2) if avg_net_win is not None and avg_net_loss is not None and avg_net_win > avg_net_loss else None,
            "gross_break_even_win_rate_pct": round(-(sum(gross_losses) / len(gross_losses)) / ((sum(gross_wins) / len(gross_wins)) - (sum(gross_losses) / len(gross_losses))) * 100, 2) if gross_wins and gross_losses else None,
        },
        "by_rsi_band": group(rows, "rsi_band"),
        "by_entry_bar_range": group(rows, "entry_bar_range_band"),
        "by_exit_reason": group(rows, "exit_reason"),
        "by_symbol_side": group(rows, "symbol_side"),
        "trades": rows,
        "data_quality": quality,
        "funding_quality": funding_quality,
        "trading_enabled": False, "execution_enabled": False,
        "limitations": [
            "Signal score is recomputed from the exact previous closed candle; it is not a new or tuned signal.",
            "Entry candle OHLC range does not reveal intrabar price ordering; stop-first handling remains conservative.",
            "Only three short OOS windows and 72 trades are available; subgroup results are descriptive, not statistically conclusive.",
        ],
    }
    for r in rows:
        r["symbol_side"] = r["symbol"] + "_" + r["side"]
    payload["by_symbol_side"] = group(rows, "symbol_side")
    OUT.write_text(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    lines = [
        "# ATLAS Entry Quality Diagnostics", "",
        f"Generated: {payload['generated_at']} | Status: {payload['status']}", "",
        "> Research-only. No strategy parameters or risk settings changed.", "",
        "## PnL bridge", "",
        "| Gross PnL | Fees | Funding paid | Net PnL | Fees / absolute net loss |",
        "|--:|--:|--:|--:|--:|",
        f"| {gross:.4f} | {fees:.4f} | {funding_paid:.4f} | {net:.4f} | {payload['pnl_bridge']['fees_as_pct_of_abs_net_loss']}% |",
    ]
    exp = payload["expectancy_diagnostics"]
    lines += ["", "## Win-rate and expectancy", "",
        f"Actual win rate: {exp['actual_win_rate_pct']}% across {exp['wins']} wins / {exp['losses']} losses.",
        f"Net break-even win rate at observed average win/loss: {exp['net_break_even_win_rate_pct']}%.",
        f"Gross break-even win rate before fees/funding: {exp['gross_break_even_win_rate_pct']}%.",
        f"Average net winner: ${exp['average_net_win_usd']} · Average net loser: ${exp['average_net_loss_usd']}",
    ]
    for title, key in [
        ("By symbol", "by_symbol"), ("By symbol and side", "by_symbol_side"),
        ("By side", "by_side"), ("By signal score band", "by_signal_score"),
        ("By exact side and signal score", "by_signal_score_exact"),
        ("By RSI band", "by_rsi_band"), ("By entry-candle range", "by_entry_bar_range"),
        ("By exit reason", "by_exit_reason"),
    ]:
        lines += ["", f"## {title}", "", "| Group | Trades | Win rate | Gross PnL | Fees | Net PnL | PF |", "|:--|--:|--:|--:|--:|--:|--:|"]
        for name, m in payload[key].items():
            lines.append(f"| {name} | {m['trades']} | {m['win_rate_pct']}% | {m['gross_pnl_usd']} | {m['fees_usd']} | {m['net_pnl_usd']} | {m['profit_factor']} |")
    lines += ["", "## Example losing trades (largest net losses)", "", "| Symbol | Side | Entry | Score | RSI | ATR % | Entry range (ATR) | Exit | Net PnL |",
              "|:--|:--|:--|--:|--:|--:|--:|:--|--:|"]
    for r in sorted(rows, key=lambda x: float(x["net_pnl"]))[:12]:
        lines.append(f"| {r['symbol']} | {r['side']} | {r['entry_time']} | {r['signal_score']:.2f} | {r['rsi_14']:.1f} | {r['atr_pct']:.2f} | {r['entry_bar_range_atr']:.2f} | {r['exit_reason']} | {r['net_pnl']:.2f} |")
    lines += ["", "## Limitations", *[f"- {x}" for x in payload["limitations"]], ""]
    MD.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({
        "status": payload["status"], "trade_count": len(rows), "pnl_bridge": payload["pnl_bridge"],
        "by_symbol": payload["by_symbol"], "by_symbol_side": payload["by_symbol_side"],
        "by_score": payload["by_signal_score"], "by_rsi": payload["by_rsi_band"],
        "by_entry_range": payload["by_entry_bar_range"],
        "by_exit": payload["by_exit_reason"],
        "worst_trades": sorted([{k:x[k] for k in ("symbol","side","entry_time","signal_score","rsi_14","atr_pct","entry_bar_range_atr","exit_reason","net_pnl")} for x in rows], key=lambda x:x["net_pnl"])[:8],
        "reports": [str(OUT), str(MD)]
    }, indent=2, ensure_ascii=False))

if __name__ == "__main__":
    main()
