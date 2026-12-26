# ATLAS Phase G — Step 3: Knowledge Coverage Audit

Date: 2026-12-25
Status: Implemented; initial offline audit completed.

## Objective

Expose research-domain gaps in the curated knowledge corpus before expanding the advisor's subject matter. The audit is descriptive and read-only; it must not imply that a topic is well-supported merely because an entry exists.

## Deliverables

- `knowledge/coverage_targets.json`: 16 explicit ATLAS knowledge targets, priority labels, matching domains/tags, and minimum entry counts.
- `scripts/audit_knowledge_coverage.py`: deterministic offline audit that loads the validated registry and emits JSON.
- The report lists matched entry IDs, counts, coverage status, and explicit limitations.
- No corpus entries, sources, trading logic, or production data are modified by the audit.

Run:

```powershell
& .\.venv\Scripts\python.exe scripts\audit_knowledge_coverage.py
```

## Initial result (superseded by Step 4)

The initial scan from the 18-entry corpus found the following baseline across 16 targets:

| Status | Targets |
|---|---:|
| Covered by entry-count rule | 9 |
| Partial | 1 |
| Gap | 6 |

Core gaps:
- Macroeconomics, inflation, rates, and central-bank policy.
- Fiat FX markets, currency regimes, and carry.
- Equities, earnings, valuation, and corporate events.
- Gold, precious metals, and commodity drivers.

Other gaps:
- Cross-asset relationships and macro regime transmission.
- ETF, fund, and institutional flow methodology.

Partial:
- News/event research, provenance, and impact attribution.

## Interpretation constraints

"Covered" means only that the configured number of matching entries exists. It does not certify:
- Source availability or freshness.
- Independence or quality of sources.
- Accuracy of claims or their applicability to current market conditions.
- Retrieval quality for every subtopic.
- Completeness of coverage for a given instrument or jurisdiction.

The matcher uses domain and tag presence; broad tags can create false-positive matches. The audit is a triage tool, not a content-quality certification.

The Step 4 expansion added 8 entries and 13 source records; the Step 5 expansion added 4 entries and 8 source records. The latest 30-entry audit now reports 16 covered, 0 partial, and 0 gaps by the configured count rules. This remains a count-based triage signal, not a source-quality certification; see PHASE_G_STEP_5_FX_EQUITY_RESEARCH_DEPTH.md.

## Next research sequence

After Step 5, prioritize the remaining evidence-quality work in this order:
1. FX regimes, balance-of-payments context, and forward/derivative mechanics.
2. Equity accounting quality, valuation methods, and earnings-event analysis.
3. Source freshness, independence, and claim-level support across every domain.

Do not add unsupported summaries simply to increase counts. Every future entry must have claim-specific sources, scope, limitations, and a clear evidence class.

## Safety decision

**Advisory-only. Execution authority: none.**
