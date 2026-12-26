# ATLAS Phase G — Step 7: Claim-Level Citation Coverage Audit

Date: 2026-12-25
Status: Implemented; focused suite passed.

## Objective

Move beyond answer-level citation-ID validation and expose which Evidence, Observations, and Hypotheses claim-lines carry citations or are explicitly grounded in supplied input.

## Changes

- Added immutable ClaimCitation and CitationAudit data contracts.
- ResearchAdvice now includes a citation_audit summary alongside the existing answer, source references, and parsed sections.
- The audit treats each non-empty line in Observations, Evidence, and Hypotheses as one claim unit.
- Evidence claim-lines receive one of:
  - allowlisted_citation
  - no_curated_evidence_available
  - uncited_evidence
- Observation lines without curated citations are marked as input_context_unattributed when supplied context exists, otherwise uncited_observation.
- Uncited hypotheses are explicitly tracked and are not misrepresented as evidence.
- The audit fails when the Evidence section is missing/empty or contains an uncited factual claim.
- Unsupported citation IDs continue to raise before the audit result is returned.
- Prompt contract now asks for one factual claim per Evidence bullet and a citation per claim, or an explicit statement that curated evidence is unavailable.

## Compatibility and interpretation

- The legacy answer string and existing source metadata remain unchanged.
- Unstructured model output remains available but reports that the citation audit was not performed.
- The audit is syntactic. It checks claim-line/citation association and allowlist identity; it does not determine whether the cited publication actually supports the claim.
- A claim can still be factually wrong while carrying a syntactically valid citation. Claim-to-source semantic verification remains a separate future task.

## Verification

- Focused advisor/knowledge/architecture suite: **28 passed** in 5.59 seconds.
- Full repository regression after Step 7: **2,210 passed** in 681.66 seconds; exit code 0.
- Compileall and git diff check passed.
- Tests cover cited evidence, uncited factual evidence, explicit absence of curated sources, supplied-context observations, and unstructured-output compatibility.
- No live model/API calls were made; tests use injected fake clients.
- No strategy, risk, broker, execution, feed, scheduler, or production database integration was introduced.

## Safety decision

**Advisory-only. Execution authority: none.**
