# ATLAS Feed-Based Regime Backtesting

## Run

From the project root:

```powershell
$env:PYTHONPATH = 'E:\ATLAS'
.\.venv\Scripts\python.exe -m app.analysis.feed_regime_backtest
```

Defaults evaluate BTCUSDT, ETHUSDT, and SOLUSDT on 1h, 4h, and 1d. To run a smaller sample:

```powershell
.\.venv\Scripts\python.exe -m app.analysis.feed_regime_backtest --symbols BTCUSDT --timeframes '1h,4h'
```

The runner reads data/market_feed.sqlite through a SQLite read-only URI. It excludes any candle whose open timestamp plus timeframe duration is later than the run timestamp, validates OHLCV values, rejects duplicate/out-of-order rows, and reports estimated data gaps.

## Method

- Existing fixed ATLAS StrategyEngine is used for both baseline and regime-gated runs.
- Backtest costs are set to 0.10% fee and 0.05% slippage per side by default; stop-loss is 1.5 ATR and take-profit is 3 ATR.
- The full-history comparison is exploratory.
- The primary comparison is a chronological 70/30 holdout. The strategy is forced to HOLD before the cutoff; historical candles remain available for indicator warm-up.
- A separate three-fold expanding walk-forward check evaluates disjoint chronological OOS intervals. Each fold receives prior candles only for indicator/regime warm-up, and the strategy is forced to HOLD until that fold's OOS start.
- No parameter fitting or selection occurs on any holdout/fold. The three-fold check measures temporal stability; it is not a parameter optimizer or a claim of statistical significance.
- Regime labels are computed causally from the trailing closed-candle window. The regime of the decision candle is assigned to the next-open trade.
- Insufficient history is explicitly reported; no synthetic performance is filled in.

## Output

The runner writes:

- reports/research/regime_backtest_latest.json
- reports/research/regime_backtest_latest.md

The localhost dashboard exposes the report through GET /api/regime-backtest and renders the chronological holdout comparison. The dashboard only reads the report; running the CLI is a separate manual research action.

## Safety boundary

This module does not import the trading orchestrator, connect to private exchange endpoints, modify risk settings, or place orders. Both the main ATLAS database and the isolated feed database are left untouched.


## Portfolio-model limitation

The existing BacktestEngine compounds full account capital on each sequential trade. It does not model concurrent positions or realistic portfolio position sizing; these returns are not directly comparable to a risk-sized multi-position portfolio.
