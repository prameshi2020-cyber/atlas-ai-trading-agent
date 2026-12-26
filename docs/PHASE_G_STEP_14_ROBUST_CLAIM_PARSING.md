# ATLAS Phase G — Step 14: Robust Claim-Unit Parsing

Date: 2026-12-25
Status: Implemented; focused and full repository verification passed.

## Objective

Make the claim-level citation audit resilient to ordinary Markdown formatting without weakening its citation requirements.

## Changes

- Reworked claim extraction to group wrapped Markdown bullet lines into a single claim unit.
- Blank lines delimit paragraph claim units; new bullets always begin a new unit.
- Preserved per-claim citation extraction and allowlist enforcement.
- Replaced broad substring heuristics for "no source" with an exact, anchored declaration:
  `No curated source available:`
- A sentence such as "No curated source was found, but [uncited factual claim]" can no longer bypass the Evidence citation check.
- Updated the system and user prompt contracts to require the exact absence-of-source prefix and prohibit appending unsupported factual claims to that declaration.

## Compatibility and limitations

- The legacy answer text, seven parsed sections, source metadata, and CitationAudit fields remain compatible.
- The parser treats each Markdown bullet as one claim and joins wrapped continuation lines. Plain paragraphs are grouped until a blank line.
- This remains a deterministic syntactic audit, not semantic entailment verification. It cannot prove a cited source actually supports the statement.
- Multiple independent factual statements placed in one bullet remain a model-formatting failure; the prompt explicitly requires one claim per bullet.

## Verification

- Advisor tests: **20 passed** in 4.24 seconds.
- Focused knowledge/research/architecture suite: **41 passed, 2,172 deselected** in 9.61 seconds.
- Full repository regression: **2,213 passed** in 739.79 seconds; exit code 0.
- Shadow DB read-only verification: SHA-256 `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`, integrity `ok`, zero FK violations, two tables; unchanged.
- Compileall and git diff check passed.
- Tests cover wrapped bullets, separate bullets, exact no-source declaration, and an ambiguous no-source phrase that must fail citation coverage.
- No live model/API calls, production database writes, feed changes, or execution integrations.

## Safety decision

**Advisory-only. Execution authority: none.**
