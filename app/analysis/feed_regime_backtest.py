"""Read-only regime-aware backtest runner over the isolated public market feed."""
from __future__ import annotations
import argparse, json, math, sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from typing import Any
import numpy as np
import pandas as pd
from app.analysis.atr_sensitivity import _build_features
from app.analysis.regime_backtest import (
    run_chronological_holdout,
    run_expanding_walk_forward,
    run_regime_aware_backtest,
)
from app.analysis.strategy import StrategyEngine

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = ROOT / "data" / "market_feed.sqlite"
DEFAULT_OUTPUT = ROOT / "reports" / "research"
DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
DEFAULT_TIMEFRAMES = ("1h", "4h", "1d")
TIMEFRAME_SECONDS = {"1m":60,"5m":300,"15m":900,"30m":1800,"1h":3600,"4h":14400,"1d":86400}
COLUMNS = ["timestamp","open","high","low","close","volume"]

def _readonly_uri(path: Path) -> str:
    return f"file:{quote(path.resolve().as_posix(), safe='/:')}?mode=ro"

def load_closed_feed_candles(db_path: str | Path, symbol: str, timeframe: str, *, now: datetime | None = None):
    if timeframe not in TIMEFRAME_SECONDS:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"market feed database not found: {path}")
    conn = sqlite3.connect(_readonly_uri(path), uri=True, timeout=10)
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "market_candles" not in tables:
            raise ValueError("market_feed.sqlite has no market_candles table")
        rows = conn.execute("""SELECT timestamp,open,high,low,close,volume FROM market_candles
            WHERE symbol=? AND timeframe=? ORDER BY timestamp ASC""",(symbol,timeframe)).fetchall()
    finally:
        conn.close()
    frame = pd.DataFrame(rows,columns=COLUMNS)
    if frame.empty:
        return frame, {"rows_stored":0,"rows_closed":0,"forming_candles_excluded":0,"missing_intervals":0,"gap_count":0,"data_quality":"NO_DATA"}
    frame["timestamp"] = pd.to_datetime(frame["timestamp"],utc=True,errors="coerce")
    for col in ("open","high","low","close","volume"):
        frame[col] = pd.to_numeric(frame[col],errors="coerce")
    if frame.isna().any().any() or frame["timestamp"].duplicated().any() or not frame["timestamp"].is_monotonic_increasing:
        raise ValueError(f"{symbol} {timeframe}: null, duplicate, or unordered rows")
    numeric = frame[["open","high","low","close","volume"]].to_numpy(dtype=float)
    if not np.isfinite(numeric).all():
        raise ValueError(f"{symbol} {timeframe}: non-finite OHLCV values")
    prices=frame[["open","high","low","close"]]
    if (prices<=0).any().any() or (frame["volume"]<0).any() or (frame["high"]<prices[["open","close"]].max(axis=1)).any() or (frame["low"]>prices[["open","close"]].min(axis=1)).any() or (frame["high"]<frame["low"]).any():
        raise ValueError(f"{symbol} {timeframe}: invalid OHLCV values")
    current=pd.Timestamp(now or datetime.now(timezone.utc))
    current=current.tz_localize("UTC") if current.tzinfo is None else current.tz_convert("UTC")
    interval=TIMEFRAME_SECONDS[timeframe]
    stored=len(frame)
    frame=frame.loc[frame["timestamp"]+pd.to_timedelta(interval,unit="s")<=current].reset_index(drop=True)
    missing=gap_count=0
    if len(frame)>1:
        deltas=frame["timestamp"].diff().dt.total_seconds().dropna()
        mask=deltas>interval*1.5
        gap_count=int(mask.sum())
        missing=int(sum(max(0,round(float(x)/interval)-1) for x in deltas[mask]))
    pct=missing/max(1,len(frame)+missing)*100
    quality="GOOD" if pct<=1 else "GAPS" if pct<=5 else "DEGRADED"
    meta={"rows_stored":stored,"rows_closed":len(frame),"forming_candles_excluded":stored-len(frame),
          "start":frame["timestamp"].iloc[0].isoformat() if len(frame) else None,
          "end":frame["timestamp"].iloc[-1].isoformat() if len(frame) else None,
          "missing_intervals":missing,"gap_count":gap_count,"estimated_missing_pct":round(pct,3),"data_quality":quality}
    return frame,meta

def _pair_report(symbol,timeframe,candles,quality,*,fee_pct,slippage_pct,initial_capital,min_segment_trades,min_candles):
    base={"symbol":symbol,"timeframe":timeframe,"data":quality}
    if len(candles)<min_candles:
        return {**base,"status":"INSUFFICIENT_DATA","message":f"Need {min_candles} closed candles; found {len(candles)}."}
    featured=_build_features(candles,fast_period=9,slow_period=21,atr_period=14)
    options={"initial_capital":initial_capital,"fee_pct":fee_pct,"slippage_pct":slippage_pct,"stop_loss_atr":1.5,"take_profit_atr":3.0}
    full=run_regime_aware_backtest(symbol,featured,StrategyEngine,min_segment_trades=min_segment_trades,**options).to_dict()
    hold=run_chronological_holdout(symbol,featured,StrategyEngine,train_fraction=0.70,**options)
    walk_forward=run_expanding_walk_forward(
        symbol,featured,StrategyEngine,folds=3,initial_train_fraction=0.55,
        warmup_bars=120,**options
    )
    return {**base,"status":"COMPLETE","full_history":full,"chronological_holdout":hold,
            "expanding_walk_forward":walk_forward,
            "interpretation":{"holdout_is_primary":True,"full_history_is_exploratory":True,
                              "walk_forward_checks_temporal_stability":True,"small_samples_are_not_evidence":True}}

def run_feed_regime_backtests(*,db_path=DEFAULT_DB,symbols=DEFAULT_SYMBOLS,timeframes=DEFAULT_TIMEFRAMES,
    fee_pct=0.10,slippage_pct=0.05,initial_capital=10000.0,min_segment_trades=5,min_candles=120,now=None):
    if not math.isfinite(fee_pct) or fee_pct<0: raise ValueError("fee_pct must be finite and non-negative")
    if not math.isfinite(slippage_pct) or not 0<=slippage_pct<100: raise ValueError("slippage_pct must be in [0,100)")
    if not math.isfinite(initial_capital) or initial_capital<=0: raise ValueError("initial_capital must be positive")
    if min_segment_trades<1 or min_candles<60 or not symbols or not timeframes: raise ValueError("invalid minimums, symbols, or timeframes")
    generated=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    pairs=[]
    for symbol in symbols:
        for tf in timeframes:
            try:
                candles,quality=load_closed_feed_candles(db_path,symbol.upper(),tf,now=generated)
                pairs.append(_pair_report(symbol.upper(),tf,candles,quality,fee_pct=fee_pct,slippage_pct=slippage_pct,
                    initial_capital=initial_capital,min_segment_trades=min_segment_trades,min_candles=min_candles))
            except Exception as exc:
                pairs.append({"symbol":symbol.upper(),"timeframe":tf,"status":"FAILED","message":f"{type(exc).__name__}: {str(exc)[:240]}"})
    complete=sum(p["status"]=="COMPLETE" for p in pairs)
    insufficient=sum(p["status"]=="INSUFFICIENT_DATA" for p in pairs)
    failed=sum(p["status"]=="FAILED" for p in pairs)
    return {"schema_version":1,"generated_at":generated.isoformat(),
        "status":"HEALTHY" if complete==len(pairs) and failed==0 else "PARTIAL" if complete else "UNAVAILABLE",
        "source":"isolated public market_feed.sqlite (SQLite read-only)","database":str(Path(db_path)),
        "trading_enabled":False,"execution_enabled":False,
        "settings":{"symbols":list(symbols),"timeframes":list(timeframes),"initial_capital":initial_capital,
            "fee_pct_per_side":fee_pct,"slippage_pct_per_side":slippage_pct,"stop_loss_atr":1.5,"take_profit_atr":3.0,
            "chronological_train_fraction":0.70,"min_segment_trades":min_segment_trades,"min_candles":min_candles},
        "summary":{"pairs_requested":len(pairs),"pairs_complete":complete,"pairs_insufficient_data":insufficient,"pairs_failed":failed},
        "warnings":["70/30 chronological holdout is the primary comparison; full-history metrics are exploratory.",
            "The strategy is fixed and is not fitted or optimized on the holdout.",
            "The separate three-fold expanding walk-forward check uses disjoint chronological OOS intervals and prior candles only for warm-up; it is not parameter optimization.",
            "Historical simulations are not forecasts or evidence of future profitability.",
            "Feed history is capped at 2,000 candles per pair; calendar coverage differs by timeframe.",
            "Fees and slippage are assumptions and may differ from actual venue execution.",
            "The existing BacktestEngine compounds full account capital per sequential trade; it does not model concurrent positions or realistic portfolio position sizing."],"pairs":pairs}

def render_markdown(payload):
    lines = [
        "# ATLAS Regime-Aware Backtest · Public Feed",
        "",
        f"Generated: {payload['generated_at']} | Status: {payload['status']} | Source: {payload['source']}",
        "",
        "> Research only. No live execution. Source SQLite is read-only.",
        "",
        "## Chronological holdout comparison (primary)",
        "",
        "| Symbol | TF | Closed bars | Baseline trades | Baseline return | Baseline DD | Regime trades | Regime return | Regime DD | Status |",
        "|:--|:--:|--:|--:|--:|--:|--:|--:|--:|:--|",
    ]
    for pair in payload["pairs"]:
        if pair["status"] != "COMPLETE":
            lines.append(
                f"| {pair['symbol']} | {pair['timeframe']} | "
                f"{pair.get('data', {}).get('rows_closed', 0)} | — | — | — | — | — | — | {pair['status']} |"
            )
            continue
        holdout = pair["chronological_holdout"]
        baseline = holdout["baseline"]
        gated = holdout["regime_aware"]
        lines.append(
            f"| {pair['symbol']} | {pair['timeframe']} | {pair['data']['rows_closed']} "
            f"| {baseline['total_trades']} | {baseline['total_return_pct']:.2f}% "
            f"| {baseline['max_drawdown_pct']:.2f}% | {gated['total_trades']} "
            f"| {gated['total_return_pct']:.2f}% | {gated['max_drawdown_pct']:.2f}% | COMPLETE |"
        )

    lines.extend([
        "",
        "## Expanding walk-forward stability (three disjoint OOS folds)",
        "",
        "| Symbol | TF | Baseline median return | Regime median return | Baseline median DD | Regime median DD | Folds with better regime return | Folds with lower regime DD |",
        "|:--|:--:|--:|--:|--:|--:|--:|--:|",
    ])
    for pair in payload["pairs"]:
        if pair["status"] != "COMPLETE":
            continue
        wf = pair["expanding_walk_forward"]
        lines.append(
            f"| {pair['symbol']} | {pair['timeframe']} "
            f"| {wf['baseline_median_return_pct']:.2f}% | {wf['regime_median_return_pct']:.2f}% "
            f"| {wf['baseline_median_drawdown_pct']:.2f}% | {wf['regime_median_drawdown_pct']:.2f}% "
            f"| {wf['regime_better_return_folds']}/{wf['folds']} "
            f"| {wf['regime_better_drawdown_folds']}/{wf['folds']} |"
        )

    lines.extend(["", "## Data quality"])
    for pair in payload["pairs"]:
        quality = pair.get("data")
        if quality:
            lines.append(
                f"- {pair['symbol']} {pair['timeframe']}: {quality['rows_closed']} closed candles, "
                f"{quality['missing_intervals']} estimated missing intervals, "
                f"quality={quality['data_quality']}."
            )
    lines.extend(["", "## Warnings", *[f"- {warning}" for warning in payload["warnings"]], ""])
    return "\n".join(lines)

def write_report(payload,output_dir=DEFAULT_OUTPUT):
    directory=Path(output_dir); directory.mkdir(parents=True,exist_ok=True)
    jp=directory/"regime_backtest_latest.json"; mp=directory/"regime_backtest_latest.md"
    jp.write_text(json.dumps(payload,indent=2,ensure_ascii=False,allow_nan=False)+"\n",encoding="utf-8")
    mp.write_text(render_markdown(payload),encoding="utf-8")
    return jp,mp

def main(argv=None):
    parser=argparse.ArgumentParser(description="Read-only regime-aware backtests from the isolated ATLAS market feed.")
    parser.add_argument("--db",default=str(DEFAULT_DB)); parser.add_argument("--symbols",default=",".join(DEFAULT_SYMBOLS))
    parser.add_argument("--timeframes",default=",".join(DEFAULT_TIMEFRAMES))
    parser.add_argument("--fee-pct",type=float,default=0.10); parser.add_argument("--slippage-pct",type=float,default=0.05)
    parser.add_argument("--initial-capital",type=float,default=10000.0); parser.add_argument("--output-dir",default=str(DEFAULT_OUTPUT))
    a=parser.parse_args(argv)
    symbols=tuple(x.strip().upper() for x in a.symbols.split(",") if x.strip())
    tfs=tuple(x.strip() for x in a.timeframes.split(",") if x.strip())
    payload=run_feed_regime_backtests(db_path=a.db,symbols=symbols,timeframes=tfs,fee_pct=a.fee_pct,
        slippage_pct=a.slippage_pct,initial_capital=a.initial_capital)
    jp,mp=write_report(payload,a.output_dir)
    print(json.dumps({"status":payload["status"],"summary":payload["summary"],"json_report":str(jp),"markdown_report":str(mp),"trading_enabled":False},indent=2))
    return 0 if payload["summary"]["pairs_failed"]==0 else 1

if __name__=="__main__":
    raise SystemExit(main())
