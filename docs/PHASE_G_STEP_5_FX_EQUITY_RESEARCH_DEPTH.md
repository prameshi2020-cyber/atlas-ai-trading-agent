# ATLAS Phase G — Step 5: FX Instrumentation and Equity Research Depth

Date: 2026-12-25
Status: Implemented; registry and 29-query retrieval benchmark passed.

## Objective

Remove the two remaining single-entry depth gaps identified by Step 4. Add separate, sourced methodology for FX external accounts and derivatives, and for equity valuation and earnings/reporting quality.

## Changes

Added 8 source records:
- IMF Balance of Payments and International Investment Position Manual.
- BIS 2025 OTC FX turnover statistics.
- BIS FX swaps and cross-currency basis mechanics.
- BIS research on monetary policy transmission and carry-trade unwinds.
- CFA Institute income-statement analysis.
- CFA Institute equity valuation methodology.
- CFA Institute financial-report quality.
- NYU Stern / Aswath Damodaran cost-of-capital methodology.

Added 4 entries:
1. FX balance of payments, external accounts, and market turnover.
2. FX swaps, forwards, cross-currency basis, and carry risk.
3. Equity valuation, cash-flow definitions, and cost of capital.
4. Equity earnings quality, accounting choices, and financial-report integrity.

## Guardrails

- BOP data describe external transactions over a reference period, not real-time speculative positioning.
- BIS turnover is gross market activity, not net capital flow or directional investor intent.
- FX swaps, outright forwards, and cross-currency basis swaps are distinct instruments with different cash-flow conventions.
- Carry and basis trades remain exposed to funding, leverage, counterparty, and unwind risk.
- DCF valuation must match FCFF/FCFE cash-flow definitions with the appropriate discount rate.
- Discount rates, terminal value, peer multiples, and forecasts are uncertain assumptions; the advisor must not convert them into a target price.
- Accounting red flags prompt investigation; they are not proof of fraud or manipulation.

## Verification

- Registry validation: valid; **30 entries, 51 sources**, no unresolved or unreferenced sources.
- Retrieval benchmark: **29/29 top-1**, Recall@3 100%, MRR 1.00.
- Coverage audit: **16/16 targets meet configured entry-count thresholds**, 0 partial, 0 gaps.
- Full repository regression after Step 5: **2,203 passed** in 638.57 seconds; focused knowledge/research suite: **31 passed**.
- Compileall and git diff check passed; only Git line-ending normalization warnings appeared.
- Shadow database SHA-256 remained 2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9; integrity check ok; zero foreign-key violations.
- The coverage status remains a triage signal only; it does not certify source independence, freshness, or claim-level completeness.
- No live data ingestion, external model API call, production database write, or execution integration was introduced.

## Safety decision

**Advisory-only. Execution authority: none.**
