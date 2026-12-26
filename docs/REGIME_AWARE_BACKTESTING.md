# Regime-Aware Backtesting

## Purpose

This is an offline research comparison between the existing ATLAS backtest engine and a conservative directional regime gate. It does not modify strategy scoring, portfolio risk limits, paper execution, order routing, or the live dashboard.

## Causal regime model

- A minimum of 60 completed OHLCV candles is required.
- Trend labels: BULLISH, BEARISH, RANGE, MIXED, UNKNOWN.
- Volatility labels: HIGH, NORMAL, LOW, UNKNOWN, using the median recent 14-bar range against the preceding 46-bar baseline.
- Every label is computed from a trailing prefix ending at the signal candle. Future candles are never read.
- A BUY is allowed only in BULLISH; a SELL only in BEARISH. Other regimes abstain.
- Backtest entries continue to execute at the next candle open, using the existing BacktestEngine cost and stop/target mechanics.

## Entry-regime attribution

A trade filled at candle t+1 is attributed to the regime observed on its decision candle t. The entry candle's high, low, close, and volume are not used to assign its entry regime. This avoids attributing a trade using information that was not available when the signal was made.

Segment metrics include trade count, wins/losses, win rate, compounded net trade return, realized-trade drawdown, profit factor where defined, expectancy, estimated dollar fees/slippage, and a sample-sufficiency flag. Segment return and drawdown compound only the trades assigned to that segment; they are attribution statistics, not the full account equity curve or the whole-account maximum drawdown. Fee and slippage totals are reconstructed from the existing engine's fill convention and capital progression; they are already included in net trade PnL and must not be subtracted a second time. The default minimum is five trades; smaller samples are descriptive only. A regime with no trades is not assigned fabricated zero-return performance.

Sharpe/Sortino and exposure are intentionally omitted from per-regime trade attribution: trade returns have variable holding periods, and this engine's public result object does not expose a bar-by-bar regime-tagged equity series. Adding annualized ratios here would imply a sampling frequency the data does not support.

## Chronological holdout

The `run_chronological_holdout` helper uses an ordered split (default 70% historical warm-up/development, 30% holdout). The earlier data is retained for indicator and regime warm-up, but the strategy is forced to HOLD before the cutoff. There is no random split and no parameter fitting in this helper. It is a single chronological holdout, not a rolling walk-forward optimizer.

## Example

```python
from app.analysis.strategy import StrategyEngine
from app.analysis.regime_backtest import (
    run_regime_aware_backtest,
    run_chronological_holdout,
)

report = run_regime_aware_backtest(
    "BTCUSDT",
    features,
    strategy_factory=lambda: StrategyEngine(),
    initial_capital=10_000,
    fee_pct=0.10,
    slippage_pct=0.05,
)
print(report.to_dict())

holdout = run_chronological_holdout(
    "BTCUSDT",
    features,
    strategy_factory=lambda: StrategyEngine(),
    train_fraction=0.70,
    initial_capital=10_000,
    fee_pct=0.10,
    slippage_pct=0.05,
)
print(holdout)
```

## Interpretation safeguards

- Fees and slippage are included in each trade's net PnL by the existing engine.
- Do not compare a tiny regime segment as if it were statistically reliable.
- A positive historical result is not evidence of future profitability.
- Test multiple symbols and timeframes, retain untouched out-of-sample periods, and report parameter sensitivity before considering any strategy change.
- This module is research-only. It cannot place orders or enable trading.


## Expanding walk-forward

The run_expanding_walk_forward helper adds three disjoint chronological out-of-sample folds by default. Each fold uses an expanding historical prefix and a separate OOS interval; the previous 120 candles are available only for indicator/regime warm-up, and the strategy is forced to HOLD until the OOS cutoff. The same fixed strategy is evaluated in every fold. No parameter tuning is performed. Median fold return/drawdown and the number of folds where the regime gate improves each metric are reported; fold returns are not summed into a synthetic portfolio curve.
