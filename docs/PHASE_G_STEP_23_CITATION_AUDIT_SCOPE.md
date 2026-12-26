# ATLAS Phase G — Step 23: Citation Audit Scope and Support-Verification Boundary

Date: 2026-12-26
Status: Implemented and verified; 44 focused tests passed.

## Problem

The Research Advisor already parses individual Evidence claims and rejects citation IDs that are not in the exact source allowlist supplied to the model. However, an allowlisted citation only proves that the source was included in retrieved context. The current automated audit does not independently establish that the cited source substantively supports the adjacent claim.

A successful citation-presence audit must not be presented as a completed factual source-support review.

## Changes

Extended `CitationAudit` with explicit machine-readable scope fields:

- `citation_scope = claim_presence_and_allowlist_only`
- `citation_allowlist_validated = true`
- `substantive_source_support_verified = false`
- `unverified_cited_evidence_claim_count`

The count is the number of Evidence claims that contain an allowlisted citation but have not undergone independent substantive source review. It is not a failure count; it is an explicit limitation.

The system prompt and per-request constraints now state that allowlist membership does not prove substantive support. Existing behavior remains intact:

- unsupported source IDs are rejected before the citation audit is returned;
- uncited factual Evidence claims fail the citation-presence audit;
- the explicit `No curated source available:` form remains allowed;
- observations and hypotheses retain their separate attribution statuses.

## Safety and compatibility

No source allowlist was broadened. No source was automatically marked as substantively verified. The existing `passed` field remains backward-compatible and means citation-presence/allowlist completeness only, not factual correctness.

## Remaining work

Substantive claim-to-source support requires a separate evidence-review workflow using the actual source content and claim-level mappings. It must not be inferred from publisher identity, URL reachability, source titles, or the mere presence of a source ID in retrieved context.

## Safety

**Advisory-only. Execution authority: none.** No database, collector, strategy, risk, broker, or execution path changed.
