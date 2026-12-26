# ATLAS Exit Policy Sensitivity

## Purpose

This is a research-only A/B sensitivity analysis of fixed stop-loss and take-profit ATR multiples. It keeps the baseline signal engine, symbol universe, risk budget, position limits, fees, slippage, funding, and chronological OOS windows constant. Only the stop and target distances change.

## Reproduce

```powershell
$env:PYTHONPATH='E:\ATLAS'
.\.venv\Scripts\python.exe scripts\run_exit_policy_experiments.py
```

Reports:

- `reports/research/exit_policy_experiments_latest.json`
- `reports/research/exit_policy_experiments_latest.md`

The five predeclared profiles are:
- Baseline: 1.5 ATR stop / 3 ATR target.
- Tight stop: 1 ATR / 3 ATR.
- Wide stop: 2 ATR / 3 ATR.
- Shorter target: 1.5 ATR / 2.25 ATR.
- Longer target: 1.5 ATR / 4.5 ATR.

## Interpretation

All five profiles remained negative on median chronological out-of-sample return. No alternative improved the baseline's positive-fold count; the tight-stop profile also had no positive folds and higher median OOS drawdown. The longer target reduced trade count but worsened the full-sample result and remained negative in all folds.

These results indicate that changing stop/target multiples alone has not repaired the current signal's OOS weakness. Do not select a profile based on the best median of this small shared sample. Keep the existing 1.5/3 defaults unchanged until a longer untouched forward period and independent data support a change.

The simulator is research-only. The report sets `trading_enabled=false` and `execution_enabled=false`; it does not modify the main database, Risk Manager, broker, or order routing.


## Current experiment results (2026-12-24)

| Profile | Full return | Median OOS return | Positive folds |
|---|---:|---:|---:|
| Baseline 1.5 / 3 ATR | +1.94% | -4.327% | 1/3 |
| Tight stop 1 / 3 ATR | +0.60% | -4.040% | 0/3 |
| Wide stop 2 / 3 ATR | +0.57% | -4.178% | 1/3 |
| Short target 1.5 / 2.25 ATR | +0.27% | -5.309% | 0/3 |
| Long target 1.5 / 4.5 ATR | -0.98% | -4.554% | 0/3 |

The tight-stop variant has a marginally less negative median OOS return but no positive folds and worse median OOS drawdown than baseline. The wide-stop variant retains one positive fold but does not improve the median OOS return. All five profiles remain negative on median OOS return. No exit-policy change is justified by this sample.
