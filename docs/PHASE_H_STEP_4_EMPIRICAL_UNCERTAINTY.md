# ATLAS Phase H / Step 4 — Empirical Uncertainty & Statistical Robustness

Status: Implemented; verification pending.

## Scope

`app.analysis.empirical_uncertainty` is a pure, deterministic-on-seed analytical module. It has no network, storage, scheduler, broker, strategy, RiskState, or execution integration. Every output is advisory-only and grants no execution authority.

## Implemented methods

- **Bootstrap confidence intervals:** percentile intervals for mean return or per-period Sharpe. IID resampling is explicit; moving-block resampling requires a caller-selected block length to retain local serial structure. Seed, resample count, method, and block length are returned. This is not a universal correction for non-stationarity or regime shifts.
- **Multiple testing:** Holm step-down family-wise error control, Bonferroni, and Benjamini–Hochberg FDR. The function adjusts supplied p-values; it does not invent p-values or discover unreported trials.
- **Deflated Sharpe:** a probabilistic Sharpe comparison against an expected-maximum hurdle based on the supplied number of trials, sample moments, and a normal-order-statistic approximation. Trial count completeness and equally spaced evaluation units are caller responsibilities. Serial dependence is not corrected inside this estimator; inspect block-bootstrap and ESS diagnostics separately.
- **Probability of Backtest Overfitting:** a CSCV-style split procedure over contiguous time partitions. For each half-split it selects the in-sample winner and evaluates its OOS rank. The caller must provide the full materially explored candidate universe, ordered comparable periods, realistic net returns, and leakage-free data. It is a diagnostic estimate, not a probability that a strategy will fail live.
- **Effective sample size:** a Bartlett-style initial-positive autocorrelation approximation. It discounts raw observations when positive serial correlation is present and reports the caller-supplied sample unit. It does not certify independence or convert bars into independent trades.

## Interpretation constraints

No metric proves causality, profitability, robustness across future regimes, or deployment suitability. PBO/DSR depend on the completeness of the candidate/trial universe and declared sampling assumptions. Bootstrap intervals depend on the resampling scheme and stationarity assumptions. ESS is approximate. These methods should be reported side by side, not collapsed into an opaque score.

## Non-goals

No live ingestion, broker/exchange order integration, strategy activation, parameter mutation, production database changes, or automatic investment recommendations.
