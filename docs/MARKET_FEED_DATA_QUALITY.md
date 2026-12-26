# ATLAS Market Feed Data Quality and Historical Backfill

## Audit

Run with:

```powershell
Set-Location 'E:\ATLAS'
$env:PYTHONPATH='E:\ATLAS'
python scripts/run_market_feed_quality_audit.py
```

The audit opens `data/market_feed.sqlite` in SQLite read-only mode. It checks OHLCV invariants, duplicate timestamps, continuity gaps larger than five expected candle intervals, latest candle freshness, latest ticker freshness/validity, and SQLite `quick_check`. It writes JSON and Markdown snapshots under `reports/research`.

## Historical backfill

`scripts/backfill_market_history.py` fetches public, closed Gate.io spot candles using explicit UTC `from`/`to` windows. It uses chunks of 900 candles (below the API's 1,000-candle maximum), validates every expected timestamp, and refuses partial pages. Default mode is dry-run; `--apply` is required to write. Before writing, it creates a SQLite online backup under `data/backups`. It writes only to the separate `market_feed.sqlite`, never to `atlas.db`.

Example:

```powershell
python scripts/backfill_market_history.py --days 365
python scripts/backfill_market_history.py --days 365 --apply
```

The continuous feed retention ceiling is now 10,000 candles per symbol/timeframe (previously 2,000). This allows a year of 1h history to remain available. It does not change trading behavior or broker/execution settings.

## Backfill performed (2026-12-24)

- BTCUSDT, ETHUSDT, SOLUSDT: one year of 1h candles, 8,760 validated candles per symbol, from 2025-12-24 15:00 UTC through 2026-12-24 14:00 UTC.
- BTCUSDT 1m: recovered the previously audited 307 missing candles from 2026-12-23 15:36 UTC through 20:42 UTC.
- Total fetched: 26,587 candles.
- New rows inserted: 23,500 (the rest already existed).
- Pre-write backup: `data/backups/market_feed_pre_backfill_20261224T151441Z.sqlite`.
- Post-write SQLite quick_check: `ok`.

The one-minute BTC historical gap was closed without interpolation. The feed data is public spot OHLCV; it is not trade/account data.

## Prior quality findings

Before backfill, 21 symbol/timeframe series had no invalid OHLCV rows or duplicate timestamps. The only large continuity warning was the 308-minute timestamp interval in BTC 1m. ETH and SOL 1m each had one isolated two-minute interval; these remain below the audit's five-interval alert threshold.

## Research cautions

- A recovered historical candle is not a guarantee of executable fill quality.
- The 1h history now spans one year, but one year is still a limited sample for robust strategy inference.
- Large gaps must be excluded or explicitly segmented; never interpolate missing OHLCV bars.
- Re-run the exact same predeclared OOS and transaction-cost scenarios after the data refresh.
- This work is diagnostic/research only. `trading_enabled=false` and `execution_enabled=false`.
