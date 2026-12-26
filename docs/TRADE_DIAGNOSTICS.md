# ATLAS Walk-Forward Diagnostics

## Purpose

These scripts attribute the existing baseline portfolio strategy's out-of-sample trades and run a small set of explicitly research-only entry-filter comparisons. They do not modify the strategy engine, risk manager, broker, order router, or primary trading database.

## Reproducible analysis

Run from the ATLAS root with the project virtual environment:

```powershell
$env:PYTHONPATH='E:\ATLAS'
.\.venv\Scripts\python.exe scripts\run_trade_diagnostics.py
.\.venv\Scripts\python.exe scripts\run_entry_quality_diagnostics.py
.\.venv\Scripts\python.exe scripts\run_entry_filter_experiments.py
```

Outputs:

- `reports/research/trade_diagnostics_latest.json/.md`: fold-by-fold attribution by symbol, side, entry regime, exit reason, and holding time. Each fold is rerun and reconciled against the portfolio report before being accepted.
- `reports/research/entry_quality_latest.json/.md`: signal score, RSI, ATR percentage, previous-candle indicators, entry-candle range, and gross/fees/funding/net PnL bridge.
- `reports/research/entry_filter_experiments_latest.json/.md`: baseline versus RSI exhaustion guard, ATR volatility cap, combined guard, and without-SOL universe experiment. Every filter uses only information available at the previous closed candle.

## Interpretation rules

- Entry regime and indicator buckets are descriptive associations, not causal explanations.
- Entry-candle OHLC range is only available after that candle completes; it is reported for attribution and must not be used as an entry-time filter.
- The RSI guard rejects longs above RSI 70 and shorts below RSI 30, using prior closed-candle RSI.
- The ATR cap rejects entries when prior ATR/close exceeds 2.5%; it is a single exploratory threshold, not a calibrated optimum.
- Removing SOL is a universe sensitivity test, not a recommendation to permanently exclude it.
- Results share the same limited historical sample. No variant is approved for deployment; any candidate must be evaluated on a longer untouched forward period and independent data.

## Dashboard

The read-only endpoint `/api/trade-diagnostics` serves the summarized diagnostics and filter comparison without returning the raw trade array. The dashboard panel shows the PnL bridge, symbol/exit attribution, and experiment comparison. Both report sources must be present and valid.

All outputs retain `trading_enabled=false` and `execution_enabled=false`.

## Current sample findings (2026-12-24)

- The 72 reconstructed OOS trades reconcile exactly to the three published fold metrics.
- Net win rate is 31.94%, while the observed average net win/loss requires about 42.01% wins to break even. Before fees/funding, the corresponding break-even win rate is about 38.09%.
- Gross PnL is -$721.21; modeled fees are $454.27 and funding paid is $4.26, producing net PnL of -$1,179.75. Fees are a material drag, but the gross strategy result is already negative.
- The current StrategyEngine confidence is the absolute value of a deterministic weighted score, not a calibrated probability. The observed score buckets do not establish reliable probability calibration.
- No tested filter passed all chronological folds. The RSI guard and combined guard improved median OOS return only modestly while remaining negative in two of three folds; removing SOL improved median return but all three folds remained negative and the full-sample result worsened. Keep the baseline unchanged and do not deploy any tested variant.

## Research-advisor knowledge additions (2026-12-24)

The curated knowledge base now includes explicit rules for heuristic-score calibration, net expectancy and break-even win rate, and the limits of transferring long-horizon trend-following evidence to short-horizon crypto systems. New references include AQR's century-scale trend-following study, Bailey and López de Prado's Deflated Sharpe Ratio work, and Robert Carver's *Systematic Trading*. The Research Advisor system prompt now requires it to label raw signal confidence as a heuristic unless out-of-sample calibration exists, and to evaluate net expectancy/costs rather than win rate alone.


## Cross-check with exit-policy study

The existing OOS attribution shows both directions negative (LONG: 38 trades, -$719.10 net; SHORT: 34 trades, -$460.65 net). The entry-regime buckets are also all negative in aggregate; the largest losses occurred in BULLISH_NORMAL (33 trades, -$715.00) and BEARISH_NORMAL (31 trades, -$415.59). These are small, recent samples and do not justify disabling either direction or a market regime.

The exit-policy sensitivity test likewise found no ATR stop/target profile with positive median OOS return. Together, these findings point away from a simple exit-multiple fix and toward further validation of the signal's conditional predictive value, market-regime gate, and entry timing. No directional or regime filter is being promoted to production.
