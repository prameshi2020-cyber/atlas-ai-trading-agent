# Signal Forward-Return Research Lab

## Purpose

This is a causal event-study diagnostic for the existing deterministic analysis StrategyEngine. It measures forward returns after BUY/SELL signals without simulating a portfolio, changing strategy behavior, or placing orders.

## Implementation

- Runner: app/analysis/signal_forward_returns.py
- Input: data/market_feed.sqlite, opened through the existing SQLite read-only loader.
- Symbols/timeframe: BTCUSDT, ETHUSDT, SOLUSDT, 1h.
- Horizons: 1, 3, 6, and 12 hourly bars.
- Signal: generated from feature rows through the closed decision candle only.
- Entry: next candle open.
- Exit: close at the end of the selected horizon.
- Costs: 0.10% fee and 0.05% slippage per side.
- Variants: raw BUY/SELL signals and causal trend-gated signals (BUY only when BULLISH; SELL only when BEARISH).
- Overlap: all events are reported; a separate greedy chronological sensitivity removes overlapping events per symbol and side for each horizon.

## Latest run

Generated 2026-12-24. All three symbol/timeframe pairs completed with 1,028 closed candles each.

| Horizon | Variant | Events | Non-overlap | Win rate | Mean net return | Median net return | Profit factor |
|--:|:--|--:|--:|--:|--:|--:|--:|
| 1h | Raw | 1,925 | 1,024 | 28.83% | -0.30% | -0.31% | 0.3681 |
| 1h | Regime-gated | 989 | 536 | 31.85% | -0.30% | -0.32% | 0.4192 |
| 3h | Raw | 1,925 | 566 | 37.30% | -0.25% | -0.29% | 0.6163 |
| 3h | Regime-gated | 989 | 309 | 38.42% | -0.24% | -0.31% | 0.6727 |
| 6h | Raw | 1,925 | 362 | 42.49% | -0.14% | -0.24% | 0.8245 |
| 6h | Regime-gated | 989 | 207 | 41.86% | -0.14% | -0.31% | 0.8471 |
| 12h | Raw | 1,925 | 225 | 45.66% | -0.13% | -0.23% | 0.8842 |
| 12h | Regime-gated | 989 | 137 | 41.35% | -0.35% | -0.47% | 0.7507 |

## Interpretation

- No tested horizon/variant has demonstrated robust positive net expectancy across the complete overlapping event set.
- Regime gating improves some short-horizon summary statistics, but not consistently and not enough to justify changing production behavior.
- The 12h non-overlapping raw subset is close to flat (mean -0.0066%); the gated subset remains negative (-0.0258%). This is not a validated edge.
- Per-symbol results are mixed; ETH is materially weaker than BTC and SOL in this sample.
- The regime filter is a diagnostic split, not a recommended production rule.

## Limitations

- Overlapping forward windows are dependent; event counts are not independent sample sizes.
- The non-overlap sensitivity is a greedy chronological sample, not a portfolio allocation simulation.
- The study does not model concurrent capital, position sizing, stops/targets, funding, market impact, or venue-specific fills.
- Fee and slippage assumptions are fixed and may understate real costs.
- Strategy confidence is the absolute heuristic score, not a calibrated probability.
- Results are historical diagnostics, not forecasts or evidence of future profitability.

## Safety boundary

trading_enabled=false and execution_enabled=false. The script reads only the isolated market-feed database. It does not import broker/order interfaces or alter strategy, risk, portfolio, or execution defaults.

## Reproduction

From E:\ATLAS:

    $env:PYTHONPATH='E:\ATLAS'
    & 'E:\ATLAS\.venv\Scripts\python.exe' -m app.analysis.signal_forward_returns --symbols BTCUSDT,ETHUSDT,SOLUSDT --timeframe 1h

Outputs: reports/research/signal_forward_returns_latest.json and reports/research/signal_forward_returns_latest.md.

## Rolling out-of-sample validation (added 2026-12-24)

The runner now adds five sequential OOS windows after a 168-hour (7-day) warm-up. The remaining history is divided into five contiguous windows. An event is assigned by its decision candle and is included only when its full forward horizon closes before that window ends. This prevents a trade label from leaking across fold boundaries. No model is fitted and no parameter is selected on these folds; this is a chronological stability diagnostic, not a learned walk-forward model.

Each fold reports overlapping event statistics and a greedy non-overlapping sensitivity per symbol and side. Aggregate OOS results are also split BUY/SELL and by symbol. Fold-level counts remain dependent across symbols and market regimes; non-overlap is still not a portfolio simulation.

Latest 12h raw OOS results:
- All events: 1,648; mean net -0.1717%; win rate 45.692%; PF 0.8455.
- Greedy non-overlap: 190; mean net +0.1514%; win rate 46.316%; PF 1.164.
- Fold non-overlap mean net returns: -0.0863%, -0.6151%, +1.5506%, -0.0425%, +0.0385%. The aggregate positive mean is heavily influenced by fold 3; only two of five folds are positive, and the final two are near flat/slightly positive.

Latest 12h regime-gated OOS:
- All events: 850; mean net -0.2674%; win rate 42.118%; PF 0.7951.
- Greedy non-overlap: 117; mean net +0.0740%; win rate 46.154%; PF 1.068.
- Fold non-overlap mean net returns: -0.4581%, -1.3517%, +2.0748%, +0.1812%, -0.4360%. This is not stable across folds.

Directional and cross-symbol diagnostics:
- BUY mean net return is negative for BTC, ETH, and SOL in the 12h OOS sample (-0.3528%, -0.6555%, -0.5474%).
- SELL is mixed by symbol: BTC +0.2368%, ETH -0.1605%, SOL +0.3152% at 12h.
- This asymmetry is exploratory and does not establish a robust short-side edge. The window count is small, fold results are uneven, and execution assumptions are simplified.

Conclusion: no production strategy, directional block, or regime gate is justified by this evidence. Preserve current strategy and risk settings. Continue collecting fresh data and repeat the same predeclared test on a later untouched period before considering any strategy change.


## One-year data refresh (2026-12-24, final post-backfill run)

The feed contains 8,760 closed 1h candles per symbol (BTCUSDT, ETHUSDT, SOLUSDT), spanning 2025-12-24 15:00 UTC through 2026-12-24 14:00 UTC. The report was regenerated after confirming the 10,000-candle retention setting was loaded by the single active feed service.

| Horizon | Raw non-overlap events | Raw mean net | Regime-gated non-overlap events | Gated mean net |
|--:|--:|--:|--:|--:|
| 1h | 9,169 | -0.3067% | 3,892 | -0.3039% |
| 3h | 5,068 | -0.2854% | 2,263 | -0.2529% |
| 6h | 3,250 | -0.2746% | 1,521 | -0.2421% |
| 12h | 2,051 | -0.2267% | 1,037 | -0.2734% |

At 12h, raw all-event OOS mean net return was -0.2048% (PF 0.7556); regime-gated was -0.2340% (PF 0.7574). All horizons and both variants remained negative on non-overlapping OOS events at base costs. Three symbol pairs were complete, with no insufficient-data pairs or failures.

This one-year run confirms the short-window results were not a reliable positive edge. No signal or regime change is justified. This remains an event study, not a portfolio backtest, and events are not independent observations.


## OOS subgroup decomposition (2026-12-24)

The event-study runner now persists intersections by symbol × direction, regime splits, and the same subgroup metrics within each of the five chronological OOS folds. The Markdown report exposes the OOS non-overlapping subgroup means and 12h fold-level dispersion. This is diagnostic only; subgroup slicing is not a strategy-selection process.

At 12h and base costs (0.10% fee + 0.05% slippage per side), raw OOS non-overlapping results by symbol and direction were:

| Symbol | Side | Events | Mean net | PF |
|:--|:--|--:|--:|--:|
| BTCUSDT | BUY | 355 | -0.2530% | 0.6380 |
| BTCUSDT | SELL | 323 | -0.1376% | 0.8075 |
| ETHUSDT | BUY | 359 | -0.3199% | 0.6638 |
| ETHUSDT | SELL | 314 | -0.2456% | 0.7349 |
| SOLUSDT | BUY | 344 | -0.2021% | 0.7769 |
| SOLUSDT | SELL | 320 | -0.1079% | 0.8806 |

All six raw symbol/side groups remain negative after the base cost assumptions. For the regime-gated variant, only BTC SELL is approximately flat (+0.0026% across 153 non-overlapping OOS events); the other five symbol/side groups remain negative. This isolated near-zero subgroup is not a validated edge.

Raw 12h OOS regime means (overlapping events) are also negative: BEARISH -0.0666% (3,650 events), SIDEWAYS -0.1346% (6,731), MIXED -0.2780% (3,097), and BULLISH -0.3745% (3,316). The regime-gated sample contains only BEARISH and BULLISH events by construction; these are not independent comparisons.

Fold-level symbol/side means are mixed rather than stable. Some isolated positive folds occur, but most subgroups change sign across the five windows, and several apparent positives disappear under greedy non-overlap. No symbol, side, or regime rule should be promoted from these slices. Counts are descriptive, not independent effective sample sizes; no confidence intervals or significance claims are made.

Conclusion: retain the existing strategy and regime behavior unchanged. Continue collecting untouched future data and repeat the same predeclared decomposition before considering any model or policy change. The study still does not model portfolio capital, position sizing, funding across the full year, market impact, or venue-specific fills. Trading and execution remain disabled.


## Statistical validation: synchronized block bootstrap (2026-12-24)

Added `app/analysis/bootstrap_validation.py`. The report now computes 1,000 synchronized circular moving-block bootstrap replicates using 168-hour blocks inside each of the five chronological OOS folds. The resampling preserves same-hour co-movement across BTC, ETH and SOL. Before resampling, events are greedily made non-overlapping per symbol and side within each fold. The reported intervals are event-weighted mean net-return intervals, not portfolio-return intervals.

The confirmatory family contains 48 symbol × side × horizon × variant comparisons (4 horizons × 2 variants × 6 symbol/side groups). The directional hypothesis is positive mean net return; raw one-sided bootstrap p-values are corrected using Holm's step-down procedure. **No comparison passes Holm-adjusted p < 0.05.** No subgroup demonstrates statistically supported positive expectancy under this test.

12h results at base costs:

| Variant | Symbol | Side | N | Mean net | 95% block-bootstrap CI | Positive folds |
|:--|:--|:--|--:|--:|:--|--:|
| Raw | BTC | BUY | 355 | -0.2530% | [-0.4118%, -0.0895%] | 0/5 |
| Raw | BTC | SELL | 323 | -0.1376% | [-0.3303%, +0.0844%] | 1/5 |
| Raw | ETH | BUY | 359 | -0.3199% | [-0.5376%, -0.0978%] | 0/5 |
| Raw | ETH | SELL | 314 | -0.2456% | [-0.4856%, +0.0079%] | 0/5 |
| Raw | SOL | BUY | 344 | -0.2021% | [-0.4080%, -0.0246%] | 2/5 |
| Raw | SOL | SELL | 320 | -0.1079% | [-0.3356%, +0.1302%] | 2/5 |
| Regime-gated | BTC | BUY | 149 | -0.3378% | [-0.5949%, -0.0482%] | 1/5 |
| Regime-gated | BTC | SELL | 153 | +0.0026% | [-0.2911%, +0.3256%] | 2/5 |
| Regime-gated | ETH | BUY | 167 | -0.5218% | [-0.8876%, -0.1463%] | 0/5 |
| Regime-gated | ETH | SELL | 174 | -0.2378% | [-0.5612%, +0.0698%] | 2/5 |
| Regime-gated | SOL | BUY | 189 | -0.2902% | [-0.5847%, +0.0088%] | 2/5 |
| Regime-gated | SOL | SELL | 187 | -0.1054% | [-0.4564%, +0.2567%] | 3/5 |

The near-zero BTC SELL gated estimate is especially uncertain: its interval spans both materially negative and positive outcomes, and only two of five folds are positive. It is not evidence of an edge. Several raw groups have intervals entirely below zero under the fixed cost assumptions; this is evidence against those event-level means, not a basis for a new trading rule.

Regime bootstrap splits are descriptive only and excluded from the 48-test confirmatory family. For 12h raw events, the non-overlapping means and 95% intervals were BEARISH -0.0512% [-0.3504%, +0.2739%], BULLISH -0.3363% [-0.6294%, -0.0317%], MIXED -0.2627% [-0.4676%, -0.0598%], and SIDEWAYS -0.2129% [-0.3332%, -0.0717%].

Limitations: the 168-hour block length is a fixed design choice and block-length sensitivity has not yet been run; intervals are conditional on the greedy non-overlap rule and current event-study construction; the analysis is not a capital-weighted portfolio simulation and does not model funding for the full year, market impact, or venue-specific fills. Do not select or alter signals based on these subgroup results. Keep strategy and risk policies unchanged and continue paper-only observation.


## Bootstrap block-length robustness check

The primary inferential analysis continues to use synchronized 168-hour (seven-day) circular moving blocks. A separate robustness-only analysis recomputes 12-hour OOS subgroup confidence intervals using 24-, 72-, and 168-hour blocks for raw and regime-gated variants. This check is descriptive: it does not add tests to, or change, the predeclared 48-comparison Holm family. Event-weighted intervals are not portfolio-return intervals. Any subgroup whose interval changes sign across block lengths should be treated as sensitive to dependence assumptions rather than as evidence of a tradable edge.
