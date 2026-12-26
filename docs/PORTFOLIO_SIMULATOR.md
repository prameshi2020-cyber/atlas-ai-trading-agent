# ATLAS Concurrent Portfolio Simulator

## Purpose and safety boundary

This is a separate, research-only portfolio simulator. It reads the isolated public market feed in read-only mode and does not import, mutate, or call the live paper broker, risk manager, order router, or primary trading database. The report always sets `trading_enabled=false` and `execution_enabled=false`.

## Baseline assumptions

- Starting equity: $10,000.
- Risk budget: 1% of current marked equity per position, including modeled entry/stop friction.
- Maximum concurrent positions: 3.
- Maximum notional per position: 33% of marked equity.
- Maximum aggregate notional: 100% of marked equity.
- Daily entry halt: 5% equity loss from the UTC-day starting equity.
- Drawdown entry halt: 10% below the running equity peak.
- Fees: 0.10% per side.
- Slippage: 0.05% per side.
- Historical Gate.io settled funding rates are applied at recorded settlement timestamps when available; long/short payer direction is modeled explicitly.
- Stop loss: 1.5 ATR; take profit: 3 ATR.
- Default universe: BTCUSDT, ETHUSDT, SOLUSDT.

The position and total-exposure caps are independent of the risk budget. Actual size is the minimum of stop-risk sizing, per-position notional capacity, and remaining portfolio exposure capacity. Friction is included in stop-risk sizing. Entry costs and unrealized entry slippage are also considered when calculating notional caps.

## Causal execution model

1. Only completed candles are loaded from `market_feed.sqlite`.
2. Each signal is generated from the previous synchronized candle close.
3. Orders are modeled at the next synchronized candle open, with adverse slippage.
4. Existing positions are checked for gap-through stops/targets and then intrabar levels.
5. If both stop and target fall within one OHLC candle, stop loss wins.
6. Newly opened positions are checked against the entry candle's high/low.
7. Opposite signals close an existing position at the next open.
8. Simultaneous entries are ordered by descending signal confidence, then symbol.
9. Positions are closed at the end of the simulation window.

Only timestamps present for every selected symbol are included. This avoids mixing asynchronous portfolio snapshots, but it can discard otherwise usable candles when one symbol has a missing interval.

## Portfolio accounting and metrics

The report includes marked equity, cash, exposure, concurrent position count, trade-level quantity/notional/PnL/fees, symbol attribution, decision-regime attribution, Sharpe, Sortino, Calmar, profit factor, expectancy, win rate, turnover, average exposure, and maximum drawdown.

Daily-loss and peak-drawdown guards stop new entries. They do not automatically liquidate existing positions; consequently realized maximum drawdown can exceed the configured halt threshold while open positions continue to move or gap. Likewise, exposure caps constrain new entries, while marked exposure can exceed the configured cap after adverse price moves or equity drawdown. These are entry guardrails, not guaranteed loss or exposure ceilings.

## Robustness checks

- Three disjoint chronological out-of-sample folds, with portfolio reset per fold and prior history retained for signal warm-up.
- Double-cost and high-friction scenarios.
- Low-liquidity slippage stress (0.50% per side).
- Half-exposure scenario.
- Simultaneous 4% repricing shock across the entire selected universe.
- Funding payments are included in trade-level net PnL, portfolio cash, and walk-forward/stress runs when historical rates are available.

## Limitations

Funding history is collected from Gate.io's public settled-rate endpoint and stored separately from the primary trading database. The feed service requests an explicit historical window from the earliest stored 1h candle through the current UTC time, rather than relying on the endpoint's default recent-history window. The report checks first/last settlement timestamps against the full simulated candle span and marks the report PARTIAL when historical coverage is incomplete; non-empty history alone is not treated as full coverage. Funding events between candle opens are applied using the prior synchronized candle open as a conservative no-look-ahead notional proxy; exact-boundary events use the current candle open. With hourly candles, the exact settlement-time mark and intrabar ordering are unavailable. OHLCV alone cannot model order-book depth, partial fills, market impact, liquidation engines, borrow costs, exchange risk tiers, margin calls, or the true intrabar ordering of prices. The correlated shock is a deterministic stress scenario, not a forecast. Walk-forward folds are small-sample stability checks, not proof of predictive edge. Historical results do not imply future profitability.

## Run

```powershell
Set-Location E:\ATLAS
$env:PYTHONPATH='E:\ATLAS'
.\.venv\Scripts\python.exe -m app.analysis.portfolio_simulator --timeframe 1h
```

Reports are written to `reports/research/portfolio_simulator_latest.json` and `reports/research/portfolio_simulator_latest.md`.

## Research readiness and correlation diagnostics

Every portfolio report now includes a deterministic, advisory-only readiness gate. It checks market/funding data completeness, positive full-sample and median walk-forward returns, fold consistency, drawdown against the configured research limit, minimum profit factor, survival under double-cost stress, and minimum trade count. A pass means only that the evidence may be reviewed by a human for a paper-only trial; it never enables live or paper execution.

The report computes trailing 30- and 60-return pairwise correlations on synchronized timestamps. HIGH absolute correlation is a concentration warning, not a directional forecast and not an automatic trade veto. In addition, the simulator runs a paired correlation-aware sizing experiment against the unchanged baseline. It uses only synchronized close-to-close returns available through the prior closed candle, adjusts only the new candidate's size, and considers the direction of each open position so positively correlated same-direction exposure is penalized while offsetting exposures are not automatically treated as concentration. The factor is bounded below at 0.25; insufficient history or zero-variance returns leave size unchanged and are counted. The baseline remains the primary report and readiness-gate input; the experiment is advisory-only and never changes production risk controls or execution. The comparison includes full-sample metrics and separate chronological walk-forward results for both sizing modes.
