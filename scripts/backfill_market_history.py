"""Conservative public-API historical backfill for the isolated ATLAS market-feed DB.

Default behavior is dry-run. --apply is required to write. The script refuses
partial windows, unexpected timestamps, invalid candles, and stale/incomplete
closed-candle responses. It never opens the main atlas.db.
"""
from __future__ import annotations
import argparse, asyncio, json, sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
import httpx
from app.market.gateio import GateIoProvider

ROOT=Path(__file__).resolve().parents[1]
DB=ROOT/"data"/"market_feed.sqlite"
BACKUPS=ROOT/"data"/"backups"
BASE_URL="https://api.gateio.ws/api/v4"
SYMBOLS=("BTCUSDT","ETHUSDT","SOLUSDT")
INTERVALS={"1m":60,"5m":300,"15m":900,"30m":1800,"1h":3600,"4h":14400,"1d":86400}
CHUNK_BARS=900
HEADERS={"Accept":"application/json","User-Agent":"ATLAS-MarketData/1.0"}

def floor_interval(epoch:int,seconds:int)->int:
    return epoch-(epoch%seconds)

def expected_timestamps(start:int,end:int,seconds:int)->list[int]:
    if start>end or (end-start)%seconds: raise ValueError("Backfill range must be aligned to interval boundaries.")
    return list(range(start,end+1,seconds))

async def fetch_window(client:httpx.AsyncClient,symbol:str,timeframe:str,start:int,end:int)->list:
    seconds=INTERVALS[timeframe]
    expected=expected_timestamps(start,end,seconds)
    output=[]
    for offset in range(0,len(expected),CHUNK_BARS):
        chunk=expected[offset:offset+CHUNK_BARS]
        lo,hi=chunk[0],chunk[-1]
        response=await client.get(f"{BASE_URL}/spot/candlesticks",params={
            "currency_pair":f"{symbol[:-4]}_{symbol[-4:]}","interval":timeframe,"from":lo,"to":hi})
        response.raise_for_status()
        raw=response.json()
        if not isinstance(raw,list): raise RuntimeError(f"Unexpected API response for {symbol} {timeframe}.")
        candles=GateIoProvider._closed_candles_from_rows(symbol,timeframe,raw)
        found={int(c.timestamp.timestamp()):c for c in candles}
        missing=sorted(set(chunk)-set(found))
        extra=sorted(set(found)-set(chunk))
        if missing or extra:
            raise RuntimeError(f"Incomplete page {symbol} {timeframe}: expected={len(chunk)} received={len(found)} missing={len(missing)} extra={len(extra)}")
        output.extend(found[t] for t in chunk)
        await asyncio.sleep(0.12)
    return output

async def collect(days:int)->tuple[list,dict]:
    now=int(datetime.now(timezone.utc).timestamp())
    one_hour=INTERVALS["1h"]
    end_1h=floor_interval(now,one_hour)-one_hour
    start_1h=floor_interval(now-days*86400,one_hour)
    tasks=[(s,"1h",start_1h,end_1h) for s in SYMBOLS]
    # The previously observed BTC 1m discontinuity, confirmed via read-only audit.
    tasks.append(("BTCUSDT","1m",int(datetime.fromisoformat("2026-12-23T15:36:00+00:00").timestamp()),
                  int(datetime.fromisoformat("2026-12-23T20:42:00+00:00").timestamp())))
    all_rows=[];summary={}
    async with httpx.AsyncClient(timeout=25.0,headers=HEADERS) as client:
        for symbol,timeframe,start,end in tasks:
            rows=await fetch_window(client,symbol,timeframe,start,end)
            all_rows.extend(rows)
            summary[f"{symbol}:{timeframe}"]={"requested":len(expected_timestamps(start,end,INTERVALS[timeframe])),
                "received":len(rows),"first":rows[0].timestamp.isoformat(),"last":rows[-1].timestamp.isoformat()}
    return all_rows,summary

def apply_rows(rows:list)->dict:
    if not DB.is_file(): raise FileNotFoundError(DB)
    BACKUPS.mkdir(parents=True,exist_ok=True)
    backup=BACKUPS/f"market_feed_pre_backfill_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.sqlite"
    source=sqlite3.connect(DB,timeout=30)
    try:
        target=sqlite3.connect(backup)
        try: source.backup(target)
        finally: target.close()
        source.execute("BEGIN IMMEDIATE")
        before=source.total_changes
        source.executemany("""INSERT OR IGNORE INTO market_candles
            (symbol,timeframe,open,high,low,close,volume,timestamp)
            VALUES(?,?,?,?,?,?,?,?)""",
            [(c.symbol,c.timeframe,c.open,c.high,c.low,c.close,c.volume,c.timestamp.astimezone(timezone.utc).isoformat()) for c in rows])
        inserted=source.total_changes-before
        source.commit()
        check=source.execute("PRAGMA quick_check").fetchone()[0]
        if check!="ok": raise RuntimeError(f"SQLite quick_check failed after backfill: {check}")
        return {"inserted":inserted,"backup":str(backup),"quick_check":check}
    except Exception:
        source.rollback()
        raise
    finally: source.close()

async def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--days",type=int,default=365)
    parser.add_argument("--apply",action="store_true",help="write only after complete validation; default is dry-run")
    args=parser.parse_args()
    if not 30<=args.days<=365: parser.error("--days must be between 30 and 365")
    rows,summary=await collect(args.days)
    result={"mode":"APPLY" if args.apply else "DRY_RUN","tasks":summary,"total_fetched":len(rows),
        "trading_enabled":False,"execution_enabled":False,"main_database_touched":False}
    if args.apply: result["write"]=apply_rows(rows)
    print(json.dumps(result,indent=2,ensure_ascii=False))
if __name__=="__main__": asyncio.run(main())
