# ATLAS Phase G — Step 13: Empirical Source Review and Caveat Capture

Date: 2026-12-25
Status: Implemented and focused verification passed.

## Objective

Verify an empirical source already used by the momentum/reversal knowledge entry and capture its key methodological caveats without converting its results into a trading rule.

## Source reviewed

`wu_pinsky_2026`: Wu and Pinsky, *On the Performance of Lagged Momentum and Reversal Strategies Across Daytime and Overnight Sessions in Bitcoin and Ethereum Cryptocurrencies*, Journal of Risk and Financial Management (2026).

The exact registry URL opened successfully. The article reports:

- Hourly Kraken BTC/USD and ETH/USD observations covering 2016–2025.
- 25 ordered combinations of cash, long, short, momentum, and reversal across 12 alternative symmetric session boundaries (300 cutoff/strategy combinations).
- Selected full-sample outcomes were not statistically significant in paired bootstrap tests, and the Superior Predictive Ability test did not reject the null after accounting for the model search.
- The chronological 2016–2020 training / 2021–2025 holdout exercise showed the ETH rule persisting, while the BTC training-selected rule underperformed buy-and-hold.
- The paper's illustrative 0–2 bp cost scenarios excluded slippage, market impact, borrowing, and funding costs.

## Changes

- Added `wu_pinsky_2026` to the idempotent source verification allowlist and recorded direct-page reachability metadata.
- Updated the limitations of `momentum_and_reversal` to include this study's multiple-testing, holdout, and omitted-friction caveats. The entry still treats momentum/reversal as hypotheses, not universal rules.
- Updated source-audit regression expectations to 42 current and 9 unknown.

## Verification

- Retrieval benchmark remained **41/41 top-1**, Recall@3 100%, MRR 1.00 after the knowledge text change.
- Registry validation: 30 entries / 51 sources; no unresolved or unreferenced IDs.
- Focused knowledge/source/research suite: **35 passed**.
- Compileall and `git diff --check`: passed; Git emitted line-ending normalization warnings only.

## Limitations

This is one empirical study on two assets and one data source; it does not establish a general market law or a deployable edge. Its reported holdout result is not proof of future profitability. Page reachability does not certify every claim in the paper or independent replication.

## Safety decision

**Advisory-only. Execution authority: none.**
