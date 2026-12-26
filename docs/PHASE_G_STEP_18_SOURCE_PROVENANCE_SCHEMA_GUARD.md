# ATLAS Phase G — Step 18: Source Provenance Schema Guard

Date: 2026-12-25
Status: Implemented and focused/static verification passed.

## Problem

The source-freshness audit intentionally classifies sources with no recorded verification date as `unknown`. However, malformed or partially populated verification metadata could also fall through to an unknown-like state, making a broken provenance record look like an intentionally unverified source.

## Changes

The knowledge registry validator now treats these fields as one provenance bundle:

- `last_verified_at`
- `verification_status`
- `verification_method`
- `verification_scope`

Rules:

1. The bundle must be entirely populated or entirely unknown (`null`/absent); partial provenance is invalid.
2. A populated `last_verified_at` must be a valid ISO date.
3. Populated status, method, and scope values must be non-empty text.
4. Fully unknown sources remain valid and continue to be reported as `unknown`; this step does not pretend to verify them.

No existing source records were rewritten. The nine unknown sources remain explicitly unknown.

## Verification

- Focused knowledge/research/source-audit/architecture suite: **49 passed in 17.95 seconds**.
- `scripts/verify_phase_g.ps1 -SkipFullTests`: **PHASE_G_VERIFICATION_OK**.
- Registry: valid, 30 entries / 51 sources, no unresolved or unreferenced IDs.
- Retrieval benchmark: 41/41 top-1, Recall@3 100%, MRR 1.00.
- Source freshness: 42 current, 9 unknown, 0 stale, 0 needs-review, 0 future-dated.
- Compileall and `git diff --check`: passed; Git emitted only line-ending normalization warnings.
- The full repository regression immediately before Step 18 (after Step 17): **2,222 passed**. Step 18 has focused and full static verification; it has not yet had a separate full-suite rerun.

## Safety

**Advisory-only. Execution authority: none.** This is local schema validation only. No live URL capture, source content download, database write, collector, strategy, risk, broker, or execution change was made.
