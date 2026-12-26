# Phase H / Step 1 — Empirical Research Evidence Quality Gate

Date: 2026-12-26

## Purpose

Introduce a common, deterministic protocol gate for empirical research evidence produced by ATLAS. This is additive to the existing data-quality, walk-forward, tournament, Monte Carlo, parameter-sensitivity, and research-scorecard tools.

## Implementation

Added app/analysis/research_evidence_quality.py with immutable dataclasses:

- DatasetLineageEvidence
- StudyDesignEvidence
- EmpiricalOutcomeEvidence
- ResearchEvidencePacket
- ResearchEvidenceQualityReport

The validator checks dataset identity and lineage, SHA-256 fingerprint shape, timestamp awareness and ordering, point-in-time method declaration, revision policy, duplicate and out-of-order counts, missing-data ratio, train/test chronology, dataset coverage, walk-forward count, untouched holdout, benchmark, transaction-cost model, candidate count and multiple-testing method, preregistration, falsification controls, sample unit and size, and supplied outcome metric validity.

No file, database, network, scheduler, broker, risk, strategy, or execution access is performed.

## Status semantics

- BLOCKED: one or more hard failures exist.
- INSUFFICIENT_EVIDENCE: no hard failures, but sample size is below the configured minimum.
- REVIEW_REQUIRED: hard checks pass but one or more human-review warnings remain.
- READY_FOR_HUMAN_REVIEW: all declared checks pass without warnings.

The passed field means only that no hard failures were found. A small sample may therefore have passed=true while remaining INSUFFICIENT_EVIDENCE. Only READY_FOR_HUMAN_REVIEW sets ready_for_human_review=true.

## Deliberate limitations

- The validator does not independently verify the caller's point-in-time assertion or source verification metadata.
- Source identity/reachability does not imply claim-level support or source independence.
- It validates supplied statistical metrics; it does not calculate them.
- Sample size must be reported with its unit. Correlated raw bars are not automatically independent observations.
- A clean protocol does not prove a profitable edge, causality, future persistence, or deployment suitability.
- No composite evidence score is emitted.

## Verification

Focused regression: tests/test_research_evidence_quality.py.

The test matrix covers a complete packet, temporal leakage, missing point-in-time evidence, duplicate/out-of-order/missing data, fingerprint and revision defects, absent costs and multiple-testing method, insufficient samples, unknown source verification, missing preregistration and falsification controls, non-finite metrics, naive timestamps, study periods outside dataset coverage, invalid packet/configuration types, strict JSON serialization, and AST import boundaries.

## Safety decision

Advisory-only. Execution authority: none. This contract does not connect to StrategyEngine, RiskState, Broker, or Execution.

## Verification result

- Phase H contract and architecture regression: **20 passed**.
- Python compileall: passed.
- Phase G offline/static verification: **PHASE_G_VERIFICATION_OK**.
- Whitespace/patch check: passed.
- Full repository regression remains unverified. A broader multi-file research selection stalled during execution and was terminated; no pass is claimed for that selection.
