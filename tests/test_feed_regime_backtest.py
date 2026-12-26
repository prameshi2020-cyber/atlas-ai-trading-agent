import math
import sqlite3
from datetime import datetime, timezone

import pandas as pd

from app.analysis.feed_regime_backtest import (
    load_closed_feed_candles,
    run_feed_regime_backtests,
    write_report,
)


def make_db(path, rows):
    conn=sqlite3.connect(path)
    conn.execute("""CREATE TABLE market_candles(
        id INTEGER PRIMARY KEY, symbol TEXT, timeframe TEXT, open REAL, high REAL,
        low REAL, close REAL, volume REAL, timestamp TEXT)""")
    conn.executemany("""INSERT INTO market_candles
        (symbol,timeframe,open,high,low,close,volume,timestamp)
        VALUES(?,?,?,?,?,?,?,?)""",rows)
    conn.commit(); conn.close()


def candle_rows(count=190, timeframe="1h"):
    step=pd.Timedelta(hours=1) if timeframe=="1h" else pd.Timedelta(days=1)
    start=pd.Timestamp("2026-01-01T00:00:00Z")
    rows=[]
    for i in range(count):
        close=100.0+i*0.4+math.sin(i*1.7)*0.35
        stamp=(start+i*step).isoformat()
        rows.append(("TESTUSDT",timeframe,close-0.1,close+1,close-1,close,1000,stamp))
    return rows


def test_loader_excludes_forming_candle_and_reports_gaps(tmp_path):
    path=tmp_path/"feed.sqlite"
    rows=candle_rows(4)
    rows.append(("TESTUSDT","1h",102,104,101,103,1000,"2026-01-01T06:00:00+00:00"))
    rows.append(("TESTUSDT","1h",103,105,102,104,1000,"2026-01-01T08:00:00+00:00"))
    make_db(path,rows)
    now=datetime(2026,1,1,7,30,tzinfo=timezone.utc)
    frame,meta=load_closed_feed_candles(path,"TESTUSDT","1h",now=now)
    assert len(frame)==5
    assert meta["forming_candles_excluded"]==1
    assert meta["missing_intervals"]==2
    assert meta["gap_count"]==1
    assert meta["data_quality"]=="DEGRADED"


def test_runner_generates_chronological_comparison_and_never_touches_source_db(tmp_path):
    path=tmp_path/"feed.sqlite"
    make_db(path,candle_rows())
    before=path.read_bytes()
    payload=run_feed_regime_backtests(
        db_path=path,symbols=("TESTUSDT",),timeframes=("1h",),
        now=datetime(2026,1,10,0,0,tzinfo=timezone.utc),
    )
    assert payload["summary"]["pairs_complete"]==1
    pair=payload["pairs"][0]
    assert pair["status"]=="COMPLETE"
    assert pair["chronological_holdout"]["split_method"]=="chronological"
    assert pair["expanding_walk_forward"]["folds"]==3
    assert pair["expanding_walk_forward"]["test_intervals_disjoint"] is True
    assert pair["full_history"]["methodology"]["mode"]=="research_only"
    assert payload["trading_enabled"] is False
    assert path.read_bytes()==before
    json_path,md_path=write_report(payload,tmp_path/"reports")
    assert json_path.is_file() and md_path.is_file()
    markdown=md_path.read_text(encoding="utf-8")
    assert "Chronological holdout comparison" in markdown
    assert "Expanding walk-forward stability" in markdown


def test_runner_reports_insufficient_history_without_fake_performance(tmp_path):
    path=tmp_path/"feed.sqlite"
    make_db(path,candle_rows(50))
    payload=run_feed_regime_backtests(
        db_path=path,symbols=("TESTUSDT",),timeframes=("1h",),
        now=datetime(2026,1,4,0,0,tzinfo=timezone.utc),
    )
    assert payload["pairs"][0]["status"]=="INSUFFICIENT_DATA"
    assert "full_history" not in payload["pairs"][0]
