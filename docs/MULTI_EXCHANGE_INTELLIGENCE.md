# ATLAS Multi-Exchange Intelligence

## Scope and safety

This is an explicit, read-only collector for public perpetual-market endpoints. It queries Gate.io, Binance, Bybit, and OKX. It uses no credentials, account endpoints, or order endpoints and is not started automatically.

## Collection

Run from the project root:

```powershell
$env:PYTHONPATH='E:\ATLAS'
& 'E:\ATLAS\.venv\Scripts\python.exe' -m app.market.cross_exchange --symbols BTCUSDT ETHUSDT SOLUSDT
```

The snapshot is atomically written to `data/derivatives/cross_exchange.json`. Errors are recorded per symbol and venue. The dashboard marks snapshots older than five minutes or more than five minutes in the future as `STALE`; fewer than three reporting venues per symbol produces `PARTIAL`.

## Interpretation

- Price reference prefers mark price, falling back to last trade only if a venue does not provide a mark. Dispersion is a sanity check, not an arbitrage signal.
- Funding minimum and maximum are raw venue-reported rates. They are not averaged or normalized because funding intervals and venue methodologies may differ.
- Open-interest USD is summed across venue reports for visibility only. It is not a deduplicated global position ledger; the same economic exposure can be represented across venues and reporting methods.
- Source timestamps are shown where the venue exposes them. A collection timestamp does not make all underlying endpoints perfectly synchronous.
- Missing venue responses remain explicit errors; values are not fabricated or imputed.
- No output creates a trade instruction or changes execution permissions.
