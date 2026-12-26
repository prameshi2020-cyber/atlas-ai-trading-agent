

def test_market_feed_quality_audit_detects_large_gap_read_only(tmp_path, monkeypatch):
    import sqlite3
    from scripts import run_market_feed_quality_audit as audit

    db = tmp_path / "feed.sqlite"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE market_candles (
            id INTEGER PRIMARY KEY, symbol TEXT, timeframe TEXT, timestamp TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL
        );
        CREATE TABLE market_ticks (
            id INTEGER PRIMARY KEY, symbol TEXT, price REAL, price_change_24h REAL,
            high_24h REAL, low_24h REAL, volume_24h REAL, timestamp TEXT
        );
    """)
    con.executemany("INSERT INTO market_candles(symbol,timeframe,timestamp,open,high,low,close,volume) VALUES(?,?,?,?,?,?,?,?)", [
        ("BTCUSDT","1m","2026-12-24T10:00:00+00:00",100,101,99,100,1),
        ("BTCUSDT","1m","2026-12-24T16:00:00+00:00",100,102,99,101,1),
    ])
    con.execute("INSERT INTO market_ticks(symbol,price,price_change_24h,high_24h,low_24h,volume_24h,timestamp) VALUES(?,?,?,?,?,?,?)",
                ("BTCUSDT",101,1,102,99,10,"2026-12-24T16:00:00+00:00"))
    con.commit()
    con.close()
    monkeypatch.setattr(audit, "DB", db)
    result = audit.run_audit()
    assert result["sqlite_quick_check"] == "ok"
    assert result["series"][0]["largest_gap_minutes"] == 360
    assert any("Historical gap" in warning for warning in result["warnings"])
    con = sqlite3.connect(db)
    assert con.execute("SELECT COUNT(*) FROM market_candles").fetchone()[0] == 2
    con.close()
