# ATLAS Phase G — Step 20: Source Diversity Diagnostics

Date: 2026-12-25
Status: Implemented; focused and full static verification passed.

## Objective

The source audit already counted publishers and domains, but it did not quantify concentration. This step adds descriptive concentration metrics so the operator can see when many registered URLs may still be clustered around a small number of publishers or domains.

## Changes

`audit_knowledge_sources.py` now reports, separately for publisher labels and URL domains:

- category count;
- Herfindahl–Hirschman Index (HHI), calculated as the sum of squared source shares;
- top-three category share;
- largest single-category share.

The report explicitly labels these metrics descriptive. Publisher aliases, subsidiaries, shared ownership, syndicated research, and common underlying datasets are not resolved, so the metrics do not prove source independence. No threshold is used to automatically accept or reject research claims.

## Current corpus snapshot

For 51 registered sources:

- 34 distinct publisher labels;
- 32 distinct URL domains;
- publisher HHI: **0.047290**;
- domain HHI: **0.047290**;
- top-three publisher share: **27.451%**;
- top-three domain share: **27.451%**;
- largest single publisher/domain share: **11.765%**.

These figures are a descriptive baseline, not a statistical guarantee of independent evidence. Publisher naming aliases remain a known limitation (for example, CFTC and U.S. Commodity Futures Trading Commission are separate labels).

## Verification

- Focused knowledge/retrieval/advisor/source-audit/architecture suite: **54 passed in 20.41 seconds**.
- `scripts/verify_phase_g.ps1 -SkipFullTests`: **PHASE_G_VERIFICATION_OK**.
- Registry: valid, 30 entries / 51 sources, no unresolved or unreferenced IDs.
- Retrieval benchmark: 41/41 Top-1, Recall@3 100%, MRR 1.00; five negative controls abstained, zero false positives.
- Source freshness: 42 current, 9 unknown, 0 stale, 0 needs-review, 0 future-dated.
- Full repository regression immediately before Step 20: **2,227 passed in 2,344.50 seconds**; complete verification script returned **PHASE_G_VERIFICATION_OK** in 2,352.81 seconds.
- Compileall and `git diff --check`: passed; Git emitted only line-ending normalization warnings.

## Safety

**Advisory-only. Execution authority: none.** Offline registry reporting only. No live URL capture, source download, database write, collector, strategy, risk, broker, or execution change was made.
