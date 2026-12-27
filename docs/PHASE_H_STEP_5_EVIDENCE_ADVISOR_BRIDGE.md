# ATLAS Phase H / Step 5 — Evidence-to-Advisor Bridge

Status: Implemented; verification pending.

## Purpose

`app.analysis.evidence_advisor_bridge` provides a deterministic, non-generative bridge between research claims, the existing reviewed claim-support ledger, the knowledge source registry, a caller-supplied research-quality gate, and caller-supplied uncertainty diagnostics.

## Claim-level evidence contract

A claim receives a reviewed support status only when:
1. It references an existing review marked `reviewed`.
2. Its text exactly matches the narrow claim text in that review.
3. Its cited source IDs are a subset of sources actually assessed in that review.
4. The claim-support ledger passes its schema and referential-integrity validator.

Statuses remain distinct: `DIRECT_SUPPORT`, `PARTIAL_SUPPORT`, `CONTRADICTED`, `DOES_NOT_SUPPORT`, `MIXED`, `UNREVIEWED`, `REVIEW_NOT_FOUND`, `REVIEW_TEXT_MISMATCH`, and `SOURCE_SCOPE_MISMATCH`.

A source citation without a matching review remains unreviewed. The bridge does not use semantic similarity, fuzzy matching, LLM judgement, or aggregate source counts to infer support. Partial support is never upgraded to direct support. Contradictions are surfaced rather than averaged away.

## Research gate and uncertainty

The research-quality gate is an independent dimension. A blocked or non-passing gate prevents an overall research-ready status even when a narrow claim has a direct source review. The bridge preserves caller-supplied uncertainty diagnostics as JSON-safe metadata; it does not recompute confidence intervals, DSR, PBO, ESS, or other statistics.

No composite confidence score is created. Claim support, data quality, statistical uncertainty, and research readiness remain separate.

## Safety and limitations

- Pure in-memory processing; no network, file, database, scheduler, broker, strategy, RiskState, or execution access from this bridge.
- The underlying knowledge ledger is validated in memory; no registry mutation occurs.
- Direct support applies only to the exact narrow claim and reviewed sources. It does not certify truth, source independence, freshness, causal relevance, or applicability to a current market regime.
- The bridge does not generate advisor prose, infer absent evidence, rank assets, or issue trade instructions.
- All outputs are advisory-only with `execution_authority: none`.
