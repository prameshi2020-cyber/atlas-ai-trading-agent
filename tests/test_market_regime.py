from datetime import datetime, timedelta, timezone

from app.market.regime import analyze_market_regime


def candles(count=100, *, trend=0.15, base=100.0, range_scale=0.5, volume=1000.0):
    now = datetime.now(timezone.utc)
    rows = []
    for index in range(count):
        close = base * (1 + trend * index / 100)
        spread = close * range_scale / 100
        rows.append({
            "timestamp": (now - timedelta(hours=count-index)).isoformat(),
            "open": close - spread * 0.1,
            "high": close + spread,
            "low": close - spread,
            "close": close,
            "volume": volume,
        })
    return rows


def test_regime_requires_minimum_history_and_fails_closed():
    result = analyze_market_regime(candles(30), symbol="BTCUSDT", timeframe="1h")
    assert result["available"] is False
    assert result["status"] == "INSUFFICIENT_DATA"
    assert result["trade_instruction"] is None


def test_regime_detects_directional_trend_and_explains_it():
    bullish = analyze_market_regime(candles(trend=0.2), symbol="BTCUSDT", timeframe="1h")
    bearish_rows = candles(trend=-0.2)
    bearish = analyze_market_regime(bearish_rows, symbol="BTCUSDT", timeframe="1h")
    assert bullish["trend"] == "BULLISH"
    assert bearish["trend"] == "BEARISH"
    assert bullish["reasons"]
    assert bullish["trade_instruction"] is None
    assert bullish["advisory_only"] is True


def test_regime_classifies_volatility_relative_to_its_own_baseline():
    rows = candles(trend=0.03, range_scale=0.15)
    for index in range(86, 100):
        close = rows[index]["close"]
        rows[index]["high"] = close * 1.025
        rows[index]["low"] = close * 0.975
    result = analyze_market_regime(rows, symbol="BTCUSDT", timeframe="1h")
    assert result["volatility"] == "HIGH"


def test_regime_flags_volume_contraction_without_claiming_book_liquidity():
    rows = candles(volume=1000)
    for row in rows[-5:]:
        row["volume"] = 100
    result = analyze_market_regime(rows, symbol="BTCUSDT", timeframe="1h")
    assert result["liquidity"] == "THIN_ACTIVITY"
    assert any("volume" in reason.lower() for reason in result["reasons"])


def test_regime_detects_crowding_only_when_derivatives_are_fresh_and_concordant():
    rows = candles(trend=0.2)
    derivatives = {
        "stats_timestamp": datetime.now(timezone.utc).isoformat(),
        "funding_rate": 0.0007,
        "account_long_short_ratio": 1.8,
        "analysis": {"open_interest_change_pct": 2.5},
        "long_liquidations_usd": 0,
        "short_liquidations_usd": 0,
    }
    result = analyze_market_regime(rows, symbol="BTCUSDT", timeframe="1h", derivatives=derivatives)
    assert result["positioning"] == "CROWDED_LONG"
    assert result["liquidation_risk"] == "NO_RELIABLE_PRINTS"
    assert any("cascade" in warning.lower() for warning in result["warnings"])


def test_regime_does_not_use_stale_derivatives_or_call_cascade_from_funding():
    rows = candles()
    derivatives = {
        "stats_timestamp": "2020-01-01T00:00:00+00:00",
        "funding_rate": 0.01,
        "account_long_short_ratio": 3.0,
        "long_liquidations_usd": 1_000_000,
        "short_liquidations_usd": 0,
    }
    result = analyze_market_regime(rows, symbol="BTCUSDT", timeframe="1h", derivatives=derivatives)
    assert result["positioning"] == "UNKNOWN"
    assert result["liquidation_risk"] == "NOT_ASSESSED"
    assert any("stale" in warning.lower() for warning in result["warnings"])


def test_regime_rejects_malformed_ohlcv_rows_and_warns():
    rows = candles()
    rows[0]["close"] = float("nan")
    result = analyze_market_regime(rows, symbol="BTCUSDT", timeframe="1h")
    assert result["available"] is True
    assert any("malformed" in warning.lower() for warning in result["warnings"])


def test_cross_exchange_dispersion_warning_requires_fresh_snapshot():
    rows = candles()
    fresh = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "max_price_deviation_bps": 22.0,
    }
    result = analyze_market_regime(rows, symbol="BTCUSDT", timeframe="1h", cross_exchange=fresh)
    assert any("dispersion exceeds 15 bps" in warning for warning in result["warnings"])
