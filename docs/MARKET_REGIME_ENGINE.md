# ATLAS Market Regime Engine

## Scope

The regime engine is an explainable, read-only context classifier. It does not create buy/sell signals, position sizes, orders, or risk changes.

## Inputs and outputs

The dashboard uses up to 150 locally stored OHLCV candles and requires at least 60 valid rows. It classifies independently:

- Trend: directional, sideways, or mixed using 20-candle return, slope, and SMA20/SMA50 relationships.
- Volatility: recent median candle range relative to its own historical baseline.
- Activity: recent volume contraction/expansion relative to the preceding sample. This is an OHLCV activity proxy, not a direct order-book liquidity measure.
- Positioning: fresh funding and account long/short ratio context from the derivatives snapshot.
- Liquidation activity: reported liquidation prints combined with volatility and volume context. Funding or OI alone never proves a liquidation cascade.
- Cross-venue dispersion: a warning/context field when the multi-exchange snapshot is fresh.

## Freshness and limitations

- Candle freshness limit is max(5 minutes, three timeframe intervals).
- Derivatives context older than 15 minutes is excluded.
- Cross-exchange context older than five minutes is excluded.
- The displayed confidence is a heuristic score, not a calibrated probability.
- Insufficient history, stale timestamps, missing fields, and malformed candles are surfaced explicitly.
- Outputs are advisory context only and have no execution authority.

## Research Advisor integration

The knowledge-based Research Advisor exposes an explicit `answer_with_market_regime` method. It reads the local dashboard regime adapter for up to five requested symbols and one selected timeframe, then attaches the resulting labels, metrics, timestamps, reasons, and warnings as untrusted evidence context for the LLM.

- The bridge is opt-in; ordinary `answer()` behavior is unchanged.
- Stale or insufficient-data statuses and their warnings are preserved.
- The snapshot is not a trade signal and does not change candidate scoring, risk limits, paper execution, or order routing.
- The advisor's system prompt continues to prohibit buy/sell instructions, targets, leverage, sizing, and execution guidance.
