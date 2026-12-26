# ATLAS Phase G — Step 15: Required-Section Contract Audit

Date: 2026-12-25
Status: Implemented; focused and full repository verification passed.

## Objective

Expose precise diagnostics for incomplete, empty, or duplicated sections in structured ResearchAdvisor responses rather than returning only a boolean completeness flag.

## Changes

- Added immutable ResearchContractAudit metadata to ResearchAdvice.
- The parser now counts recognized required headings and reports:
  - missing_sections
  - empty_sections
  - duplicate_sections
- The contract audit passes only when all seven required headings appear exactly once and contain non-empty content.
- structured_complete now derives from this strict audit.
- Unstructured output is explicitly marked unaudited, incomplete, and reports all seven required sections as missing.
- Exported ResearchContractAudit from app.knowledge for typed downstream consumers.
- Existing answer text, section extraction, citation audit, and source metadata remain compatible.

## Verification

- Advisor tests: **25 passed** in 3.97 seconds.
- Focused knowledge/research/architecture suite: **46 passed, 2,172 deselected** in 15.16 seconds.
- Compileall and git diff check passed.
- Tests cover complete, unstructured, missing-section, empty-section, and duplicate-section responses.
- Full repository regression: **2,218 passed** in 716.32 seconds; exit code 0.
- Shadow DB read-only verification: SHA-256 `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`, integrity `ok`, zero FK violations; unchanged.
- No live model/API calls, production database writes, feed changes, or execution integrations.

## Safety decision

**Advisory-only. Execution authority: none.**
