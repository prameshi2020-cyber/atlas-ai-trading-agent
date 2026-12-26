# ATLAS Continuous Market Data Feed

## Architecture

The OHLCV feed runs independently of the trading application. It imports only public market-data providers and SQLite; it does not instantiate the strategy engine, paper broker, risk manager, or order executor.

- Primary candle provider: Gate.io public spot OHLCV.
- Fallback candle provider: Binance.US public spot OHLCV.
- Symbols: BTCUSDT, ETHUSDT, SOLUSDT.
- Timeframes: all supported ATLAS intervals (1m, 5m, 15m, 30m, 1h, 4h, 1d).
- Startup history: up to 999 validated, closed candles per pair.
- Poll loop: every 15 seconds; a pair is requested only after a new interval has closed.
- Retention: latest 2,000 candles per symbol/timeframe and 500 ticker observations per symbol.
- Duplicate protection: UNIQUE(symbol, timeframe, timestamp) plus INSERT OR IGNORE.
- Invalid OHLCV, incomplete bars, and naive timestamps are rejected.
- Public ticker snapshots refresh every 60 seconds for Market Watch.
- Public derivatives and cross-exchange snapshots refresh every five minutes.

## Storage isolation

The feed writes only to data/market_feed.sqlite and data/market_feed_status.json. Its isolated SQLite database contains both market_candles and market_ticks. It does not write to data/atlas.db.

The dashboard prefers fresh feed candles for charts and regime analysis, and the freshest ticker observations for Market Watch. It falls back to the original database when the isolated feed is missing or stale. Paper portfolio and risk/journal data continue to come from the original database.

## Monitoring

- Dashboard endpoint: GET /api/market-feed
- Feed status file: data/market_feed_status.json
- Feed database: data/market_feed.sqlite
- Log: logs/market_feed.log
- Feed process: python -c "from app.market.feed_service import main; main()"

The feed status includes OHLCV freshness, per-pair history depth, errors, derivative snapshot status, and cross-exchange snapshot status.

## Windows persistence

The scheduled task ATLAS-Market-Data-Feed starts the standalone feed when the current user logs in. It uses IgnoreNew multiple-instance behavior and runs under the current user's interactive session. It does not run the trading engine.

The scheduled task ATLAS-Dashboard starts the localhost-only read-only dashboard at port 8765 on logon.

## Safety boundary

This service is market-data collection and research infrastructure only. It has no exchange credentials, does not call private/account APIs, does not place or cancel orders, and cannot enable live trading. All regime labels remain advisory heuristics.
