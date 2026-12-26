# ATLAS Phase G ? Step 25: Claim-to-Source Review Batch 2

Date: 2026-12-26
Status: Implemented; source-backed review batch added to the existing ledger.

## Objective

Extend substantive claim review beyond the initial position-sizing, perpetual-funding, and social-signal entries. This batch focuses on backtest overfitting and portfolio risk.

## Review results

Six additional claims were reviewed across two more knowledge entries:

- Backtest overfitting: the Bailey et al. paper supports the relationship between multiple tested configurations and overfitting risk, the proposed CSCV/PBO method, and the limitations of conventional holdout procedures in investment backtests.
- Portfolio risk: CFA Institute material supports risk budgets, position/factor sizing, concentration, illiquidity, volatility, drawdown, VaR, and CVaR concepts.
- Correlation stress: the CFA market-risk reading discusses correlation sensitivity and stress co-movement, but does not directly establish a universal increase in correlations during stress. The claim is therefore marked partial_support, not full support.

## Current ledger snapshot

- Total claim records: 16.
- Reviewed claims: 13 across 5 of 30 entries.
- Unreviewed claims: 3.
- Source assessment outcomes: 10 supports, 3 partial_support, 0 does_not_support, 0 contradicts.
- Entry coverage: 5/30 (16.7%).

These are review-process counts, not a claim that the full knowledge corpus is validated. The PBO paper review is based on the accessible paper abstract and source metadata, not an independent replication.

## Verification

Focused claim-support and knowledge registry tests: 14 passed. The ledger remains schema-validated and read-only.

## Safety

**Advisory-only. Execution authority: none.** No retrieval ranking, advisor prompt, trading logic, RiskState, Broker, execution, or production database behavior changed.
