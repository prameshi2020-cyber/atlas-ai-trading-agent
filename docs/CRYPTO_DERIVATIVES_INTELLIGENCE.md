# ATLAS Crypto Derivatives Intelligence

## Scope and safety

The derivatives collector is an explicit, read-only research utility. It uses Gate.io public USDT perpetual-market REST endpoints. It does not authenticate, access account endpoints, submit/cancel orders, or import the trading/risk execution modules. It is not started automatically with ATLAS.

## Data collected

For each configured contract (default BTCUSDT, ETHUSDT, SOLUSDT):

- Mark and index prices plus their basis in basis points
- Current funding rate and next funding timestamp when supplied
- Open interest in contracts and USD notional when supplied by the venue (fallback estimate uses contract count × mark price × the contract's `quanto_multiplier`).
- Five-minute sampled long/short liquidation USD totals, plus taker/account/top-trader long-short ratios when supplied
- 24-hour volume when supplied by the venue
- Best bid/ask, spread in basis points
- Visible bid/ask depth within 10 bps of midpoint and normalized imbalance, converted from contract units to USD using the official contract `quanto_multiplier`.

Endpoints:
- `GET /api/v4/futures/usdt/tickers`
- `GET /api/v4/futures/usdt/contract_stats`
- `GET /api/v4/futures/usdt/order_book`
- `GET /api/v4/futures/usdt/contracts/{contract}` (contract multiplier metadata)

Official reference: https://www.gate.com/docs/developers/apiv4/en/futures/

## Collection

Run explicitly from the project root:

```powershell
$env:PYTHONPATH='E:\ATLAS'
& 'E:\ATLAS\.venv\Scripts\python.exe' -m app.market.derivatives
```

Optional symbols/output:

```powershell
& 'E:\ATLAS\.venv\Scripts\python.exe' -m app.market.derivatives --symbols BTCUSDT ETHUSDT --output 'E:\ATLAS\data\derivatives\latest.json'
```

The snapshot is atomically written to `data/derivatives/latest.json`; the immediately preceding successful snapshot is retained in the file to calculate same-symbol OI/price deltas. Errors are recorded per symbol. The dashboard checks both snapshot generation time and the exchange statistics timestamp, and marks data stale after 15 minutes. No collection was started automatically during implementation.

## Interpretation contract

- Funding is stored as a decimal fraction per funding interval; UI converts it to percent for display.
- OI USD is an estimate when derived from contract count multiplied by mark price and `quanto_multiplier`. The order-book `s` field is also contract count; depth is converted to USD using the same multiplier.
- OI changes require a previous snapshot; no change is inferred from one observation. The panel prefers contract-count OI change for positioning interpretation and keeps USD-notional change separate because price movement mechanically changes USD notional.
- Price/OI combinations are explanatory heuristics, not causal proof.
- Liquidation totals are retrospective venue-reported prints for the sampled interval; they are not liquidation heatmaps or cross-exchange totals.
- Long/short ratios describe the venue's reported cohort/measure and are not interchangeable with each other.
- Book imbalance describes displayed depth only; it is not evidence of participant intent and can change/cancel rapidly.
- Liquidation totals, reliable cross-exchange aggregates, options positioning, on-chain flows, and CVD are not claimed by this first provider. They require separate sources and explicit provenance.
- No analysis result can issue a trade instruction. All outputs are advisory-only and do not modify risk limits or strategy behavior.

## Freshness and failure handling

A missing, invalid, partial, or older-than-15-minute snapshot is shown as WAITING, INVALID, PARTIAL, or STALE. Missing fields are preserved instead of silently imputed. The snapshot is a separate artifact and does not alter `data/atlas.db`.


## Cross-exchange comparison

A separate explicit collector compares public USDT perpetual metrics across Gate.io, Binance, Bybit, and OKX:

```powershell
$env:PYTHONPATH='E:\ATLAS'
& 'E:\ATLAS\.venv\Scripts\python.exe' -m app.market.cross_exchange
```

It writes `data/derivatives/cross_exchange.json` atomically and never writes to the trading database. The local dashboard reads it through `/api/cross-exchange`.

The comparison includes venue-reported last/mark price, funding rate, open interest, and 24-hour quote turnover where available. It calculates a median reference price (preferring each venue's mark price, falling back to last trade only when needed) and maximum venue deviation in basis points. A venue price deviation above 15 bps is surfaced for review, not treated as an arbitrage signal.

Important interpretation constraints:
- Funding values are shown per venue and are not averaged: funding intervals, caps, settlement conventions, and premium-index methodology can differ.
- Open-interest USD values are venue-reported estimates/values. Their sum is a reported venue aggregate, not a deduplicated global position ledger; contract specifications and reporting conventions differ.
- Venue count and request errors are visible. A snapshot with fewer than three venues for any requested asset is PARTIAL; snapshots older than five minutes are STALE.
- Cross-venue price dispersion is a data-quality/liquidity diagnostic, not proof of executable arbitrage. Fees, latency, market impact, contract basis, and transfer constraints are not modeled.
- The collector only uses public market endpoints. It does not use API keys, account endpoints, or order endpoints.


## Funding-history API lookback constraint (2026-12-24)

The Gate.io public `GET /futures/{settle}/funding_rate` endpoint rejects `from` timestamps older than its 180-day lookback. The collector now requests a conservative 179-day window, split into contiguous 90-day-or-smaller pages with no gaps or overlaps. This avoids oversized historical requests and preserves transparent coverage metadata.

Latest successful collection after the one-year OHLCV expansion:
- BTCUSDT: 537 settled funding observations
- ETHUSDT: 537 settled funding observations
- SOLUSDT: 537 settled funding observations
- Total: 1,611 rows; no API errors.

Important: the one-year 1h OHLCV dataset is longer than the funding endpoint's available 179-day history. Any portfolio/backtest spanning the full year must therefore treat funding coverage as incomplete for the early portion. Do not silently extrapolate funding rates or label the full-year funding-adjusted simulation complete. The market feed itself remains healthy; funding coverage is a separate data-quality constraint.
