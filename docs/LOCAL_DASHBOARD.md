# Local ATLAS Dashboard

The dashboard is a read-only local web UI for market collection diagnostics, stored OHLC candles, and the paper portfolio.

## Start

From the project root:

```powershell
Set-Location E:\ATLAS
.\.venv\Scripts\python.exe -m app.dashboard_server
```

Open <http://127.0.0.1:8765>.

To use another local port:

```powershell
.\.venv\Scripts\python.exe -m app.dashboard_server --port 8766
```

## Data sources

- Market health: `data/market_status/latest.json`, atomically written by the orchestrator after each completed collector cycle.
- Market Watch: latest stored ticker record per symbol from `market_ticks`, including price, 24-hour percentage change, high, low, volume, and timestamp.
- OHLC chart: read-only SELECT queries against `market_candles`; the UI requests up to 120 recent records for the selected symbol and timeframe.
- Paper portfolio: read-only SELECT queries against `paper_account`, `paper_positions`, and the latest local `market_ticks` marks. The latest stored candle close is used only as a fallback mark.
- Risk & Strategy Intelligence: read-only risk state, open positions, recent trade journal outcomes, and pending intent history. Risk state and activity older than 24 hours are marked stale; risk-position counter mismatches are surfaced.
- Research Knowledge: local, versioned entries and source registry under `knowledge/`; search is deterministic and does not call external services.
- Crypto Derivatives Intelligence: read-only snapshot from `data/derivatives/latest.json`, populated only by the explicit Gate.io public-data collector. Funding, open interest, mark/index basis, 5-minute contract statistics, visible order-book depth, and interpretation flags retain provider timestamps and missing-field metadata. Snapshots older than 15 minutes or future-dated are flagged `STALE`; incomplete records are `PARTIAL`.
- Multi-Exchange Intelligence: read-only comparison from `data/derivatives/cross_exchange.json` across Gate.io, Binance, Bybit, and OKX. Snapshots older than five minutes are `STALE`; fewer than three venues per symbol is `PARTIAL`. Funding ranges are raw/not normalized and OI sums are venue-reported, not deduplicated.
- Market Regime Engine: explainable context from locally stored OHLCV plus only fresh derivatives/cross-exchange snapshots. It reports trend, volatility, volume activity, positioning, and liquidation context; it requires at least 60 candles and never emits a trade instruction.
- Research Pipeline & Model Validation: read-only summary of `reports/latest_research/pipeline_summary.json`, including report age, OOS candidate metrics, Monte Carlo ruin estimate, data-quality status, and rejection reasons. Reports older than 24 hours or with future timestamps are flagged `STALE`; missing or malformed reports fail closed. Candidate approval remains advisory only.
- Portfolio equity is shown only when every open position has a valid local mark. Otherwise the UI shows the missing symbols and leaves equity unavailable rather than fabricating a valuation.
- Local market marks older than five minutes are flagged `STALE`. Stale portfolio equity is explicitly labelled as a last-stored valuation, not a current valuation.

## API

- `GET /api/market-status`
- `GET /api/market-symbols`
- `GET /api/market-overview`
- `GET /api/market-data?symbol=BTCUSDT&timeframe=1m&limit=120`
- `GET /api/portfolio`
- `GET /api/risk-strategy`
- `GET /api/knowledge?q=perpetual%20funding`
- `GET /api/research-status`
- `GET /api/derivatives-intelligence`

The database is opened in SQLite read-only mode by dashboard data queries. The chart limit is clamped to 10–500 records. Symbols and timeframes are validated before querying. Market freshness is evaluated against a five-minute threshold.

## Safety boundary

- Server binds only to `127.0.0.1`; it is not exposed to the LAN or internet by default.
- No trading controls, order endpoints, broker mutations, or exchange API calls are exposed.
- Dashboard requests only read local data. They do not start ATLAS or initiate collection.
- Dashboard can run while ATLAS is stopped and displays the last stored records.
- Paper portfolio figures are simulated-account values, not a real exchange account balance.
