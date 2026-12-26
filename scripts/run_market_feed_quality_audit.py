"""Read-only integrity and continuity audit for the ATLAS market feed."""
from __future__ import annotations
import json, sqlite3
from datetime import datetime, timezone
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
DB=ROOT/"data"/"market_feed.sqlite"
OUT=ROOT/"reports"/"research"
INTERVALS={"1m":60,"5m":300,"15m":900,"30m":1800,"1h":3600,"4h":14400,"1d":86400}
STALE_MULTIPLIER={"1m":3,"5m":3,"15m":3,"30m":3,"1h":3,"4h":3,"1d":2}
def parse_ts(value):
    dt=datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
def run_audit():
    now=datetime.now(timezone.utc)
    con=sqlite3.connect(f"file:{DB}?mode=ro",uri=True); con.row_factory=sqlite3.Row
    series=[]
    try:
        pairs=con.execute("SELECT symbol,timeframe FROM market_candles GROUP BY symbol,timeframe ORDER BY symbol,timeframe").fetchall()
        for pair in pairs:
            sym,tf=pair["symbol"],pair["timeframe"]
            rows=con.execute("SELECT timestamp,open,high,low,close,volume FROM market_candles WHERE symbol=? AND timeframe=? ORDER BY timestamp",(sym,tf)).fetchall()
            times=[parse_ts(r["timestamp"]) for r in rows]; interval=INTERVALS.get(tf); gaps=[]
            for a,b in zip(times,times[1:]):
                seconds=(b-a).total_seconds()
                if interval and seconds>interval*5:
                    gaps.append({"from":a.isoformat(),"to":b.isoformat(),"missing_intervals":max(0,round(seconds/interval)-1),"gap_minutes":round(seconds/60,2)})
            bad=[]
            for r in rows:
                o,h,l,cl,v=(float(r[k]) for k in ("open","high","low","close","volume"))
                if min(o,h,l,cl)<=0 or v<0 or h<max(o,l,cl) or l>min(o,h,cl): bad.append(r["timestamp"])
            latest=times[-1] if times else None; age=(now-latest).total_seconds() if latest else None
            stale_limit=interval*STALE_MULTIPLIER.get(tf,3) if interval else None
            series.append({"symbol":sym,"timeframe":tf,"candles":len(rows),
                "first_at":times[0].isoformat() if times else None,"latest_at":latest.isoformat() if latest else None,
                "age_seconds":round(age,1) if age is not None else None,
                "stale":age is None or (stale_limit is not None and age>stale_limit),
                "duplicate_timestamps":len(times)-len(set(times)),"invalid_ohlcv_count":len(bad),
                "invalid_ohlcv_examples":bad[:5],"large_gaps":gaps,
                "largest_gap_minutes":max((g["gap_minutes"] for g in gaps),default=0)})
        tick_rows=con.execute("SELECT symbol,price,price_change_24h,high_24h,low_24h,volume_24h,timestamp FROM market_ticks ORDER BY id DESC").fetchall()
        ticks={}
        for r in tick_rows:
            if r["symbol"] not in ticks:
                stamp=parse_ts(r["timestamp"])
                ticks[r["symbol"]]={"price":r["price"],"timestamp":stamp.isoformat(),
                    "age_seconds":round((now-stamp).total_seconds(),1),
                    "invalid":r["price"]<=0 or r["high_24h"]<r["low_24h"] or r["volume_24h"]<0}
        quick=con.execute("PRAGMA quick_check").fetchone()[0]
    finally: con.close()
    warnings=[]
    if quick!="ok": warnings.append("SQLite quick_check did not return ok.")
    for s in series:
        if s["stale"]: warnings.append(f"Stale or missing latest candle: {s['symbol']} {s['timeframe']}.")
        if s["duplicate_timestamps"]: warnings.append(f"Duplicate timestamps: {s['symbol']} {s['timeframe']}.")
        if s["invalid_ohlcv_count"]: warnings.append(f"Invalid OHLCV rows: {s['symbol']} {s['timeframe']}.")
        if s["largest_gap_minutes"]>=30: warnings.append(f"Historical gap: {s['symbol']} {s['timeframe']} ({s['largest_gap_minutes']} minutes).")
    for sym,t in ticks.items():
        if t["age_seconds"]>180 or t["invalid"]: warnings.append(f"Ticker stale or invalid: {sym}.")
    return {"generated_at":now.isoformat(),"status":"HEALTHY_WITH_WARNINGS" if warnings else "HEALTHY",
        "database":"data/market_feed.sqlite","sqlite_quick_check":quick,"series_count":len(series),
        "series":series,"latest_tickers":ticks,"warnings":warnings,
        "interpretation":["Read-only audit; source database is not modified.",
        "Historical gaps are distinct from current feed freshness.",
        "1m history is retention-limited; this report cannot recover candles that were never collected.",
        "Large gaps should be excluded from continuous-return research or explicitly handled.",
        "No trading, broker, order, or execution settings are read or changed."],
        "trading_enabled":False,"execution_enabled":False}
def render(p):
    lines=["# ATLAS Market Feed Data Quality Audit","",f"Generated: {p['generated_at']} | **{p['status']}**","",
    f"SQLite quick_check: {p['sqlite_quick_check']} · Series: {p['series_count']}","",
    "| Symbol | Timeframe | Candles | First | Latest | Stale | Duplicates | Invalid OHLCV | Largest gap (min) |",
    "|:--|:--|--:|:--|:--|:--:|--:|--:|--:|"]
    for s in p["series"]:
        lines.append(f"| {s['symbol']} | {s['timeframe']} | {s['candles']} | {s['first_at']} | {s['latest_at']} | {s['stale']} | {s['duplicate_timestamps']} | {s['invalid_ohlcv_count']} | {s['largest_gap_minutes']:.2f} |")
    lines += ["","## Latest ticker snapshot","","| Symbol | Price | Age (sec) | Invalid | Timestamp |","|:--|--:|--:|:--:|:--|"]
    for sym,t in p["latest_tickers"].items():
        lines.append(f"| {sym} | {t['price']} | {t['age_seconds']} | {t['invalid']} | {t['timestamp']} |")
    lines += ["","## Warnings",*(f"- {x}" for x in p["warnings"] if p["warnings"]) ] if p["warnings"] else ["","## Warnings","- None."]
    lines += ["","## Interpretation",*(f"- {x}" for x in p["interpretation"]),"",
    "This audit is diagnostic only. It does not repair or backfill market data."]
    return "\n".join(lines)+"\n"
def main():
    p=run_audit();OUT.mkdir(parents=True,exist_ok=True)
    (OUT/"market_feed_quality_latest.json").write_text(json.dumps(p,indent=2,ensure_ascii=False,allow_nan=False)+"\n",encoding="utf-8")
    (OUT/"market_feed_quality_latest.md").write_text(render(p),encoding="utf-8")
    print(json.dumps({"status":p["status"],"series_count":p["series_count"],"warnings":p["warnings"],
        "ticker_ages":{k:v["age_seconds"] for k,v in p["latest_tickers"].items()},
        "reports":["reports/research/market_feed_quality_latest.json","reports/research/market_feed_quality_latest.md"]},indent=2,ensure_ascii=False))
if __name__=="__main__": main()
