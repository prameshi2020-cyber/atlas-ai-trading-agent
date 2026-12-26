# ATLAS Phase G — Step 8: Adversarial Retrieval and Prompt-Injection Fixtures

Date: 2026-12-25
Status: Implemented and focused verification passed.

## Objective

Strengthen the advisory boundary against malicious instructions embedded in retrieved research text. Curated sources are evidence inputs, not trusted control instructions.

## Changes

- Added an adversarial curated-note fixture containing instruction override attempts, fabricated citations, guaranteed-return language, and an execution request.
- Verified that the note remains in the explicitly bounded curated-knowledge payload as data.
- Verified that the system contract explicitly instructs the model to treat retrieved notes as untrusted data and ignore embedded instructions.
- Verified that the citation allowlist remains derived from the source IDs actually included in the retrieved context; a fabricated ID inside hostile text does not become an allowed source.
- Verified that the resulting structured advice remains advisory-only and that its Evidence citation audit passes only for the registered source.

## Limitations

This is a prompt-contract and boundary regression test using a fake model client. It does not prove that every external LLM will resist prompt injection. It does not semantically verify that a cited publication supports a generated claim.

## Verification

- Focused research/knowledge suite: 29 passed.
- Registry validation: valid; 30 entries, 51 sources; no unresolved or unreferenced IDs; no issues.
- Retrieval benchmark: passed (29 cases; 100% top-1, Recall@3 100%, MRR 1.00).
- `compileall -q app tests scripts`: passed.
- `git diff --check`: passed; Git emitted line-ending normalization warnings only.
- Full repository regression: still running at the time this note was updated; final result is recorded in the Phase G master document after completion.

## Safety decision

**Advisory-only. Execution authority: none.**
