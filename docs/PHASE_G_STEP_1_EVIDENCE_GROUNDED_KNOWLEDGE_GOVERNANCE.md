# Phase G / Step 1 — Evidence-Grounded Knowledge Governance

Date: 2026-12-25
Status: **Implemented and focused tests passed.**

## Objective

Harden ATLAS's curated research corpus before expanding the research advisor. The knowledge layer must be traceable, deterministic, source-resolved, bounded, and strictly advisory-only.

## Baseline audit

Initial read-only inspection found:
- 18 curated knowledge entries.
- 30 source-registry records.
- No duplicate entry IDs or source IDs.
- No unresolved or unused source references.
- All entries and sources had the required content fields.
- All registered source URLs used HTTPS.

This verified the current corpus's cross-file consistency, not the truth or current validity of every linked publication. Link availability and claim-level fact checking are separate research tasks.

## Implemented

### 1. Registry validator

New module: `app/knowledge/validation.py`

The validator checks:
- Required object/list structure and required non-empty entry/source fields.
- Stable identifier format and duplicate IDs.
- Every entry source reference resolves to exactly one registered source.
- No unreferenced source records.
- Absolute HTTPS source URLs.
- Positive integer registry versions when present and ISO-date update metadata when present.
- Deterministic SHA-256 digest over canonicalized entries and source registries.

The validator performs local file reads only. It has no network, database, broker, strategy, risk, or execution dependencies.

CLI:
```powershell
Set-Location E:\ATLAS
& .\.venv\Scripts\python.exe scripts\validate_knowledge_registry.py
```

### 2. Source-resolved retrieval context

Updated `app/knowledge/retriever.py`:
- Every retrieval validates the entry/source registry contract first.
- Ranking now weights title, tags, domain, ID, summary, application, and limitations; ties remain deterministic by entry ID.
- Results include a relevance score and matched terms for inspection.
- Research context resolves source IDs into title, publisher, source class, and URL.
- Context remains character-bounded and carries explicit advisory-only framing.
- The advisor still receives supplied market evidence as untrusted data and has no execution authority.

### 3. Regression coverage

New tests cover stable registry digest, duplicate IDs, unresolved references, malformed URLs, invalid dates, deterministic weighted retrieval, source resolution, and context bounds.

## Current registry validation result

- Valid: true
- Entries: 18
- Sources: 30
- Unresolved references: 0
- Unreferenced sources: 0
- Issues: 0
- Registry SHA-256: `1fbb10e0964be33e9bd9ea23f0b1c4a38441feee514af188748c18dd2fe15982`

## Focused verification

- `tests/test_knowledge_retriever.py`
- `tests/test_knowledge_validation.py`
- `tests/test_research_advisor.py`

Result: **16 passed**.
- `compileall -q app/knowledge tests/test_knowledge_validation.py`: passed.

## Explicit limits

- No live web crawling or periodic source refresh was added.
- A valid HTTPS URL is not proof that the page remains reachable or that a claim is accurately summarized.
- The knowledge base is not a signal feed and does not approve strategies.
- The advisor remains separate from candidate selection, risk state, broker, and execution.


## Step 2 — Advisor source traceability (2026-12-25)

- Added immutable `KnowledgeSourceReference` records to `ResearchAdvice` with source ID, title, publisher, source class, and URL.
- The advisor now passes an explicit `allowed_source_ids` allowlist into the model prompt.
- Prompt constraints require factual claims to use only those source IDs; unsupported claims must be marked as uncited hypotheses or reported as unavailable.
- Existing positional compatibility for the `advisory_only` and `execution_authority` fields is preserved by appending the new dataclass field after them.
- Added regression coverage for source metadata and prompt allowlist parity.
- Focused validation including dashboard tests: **42 passed in 19.06 seconds**.
- Registry CLI: valid, 18 entries, 30 sources, zero unresolved or unused sources.
- Full app/tests compileall: passed.


## Step 3 — Retrieval benchmark and citation fail-closed checks (2026-12-25)

- Added a versioned offline benchmark with 17 domain queries covering all 17 current knowledge topics.
- Added deterministic evaluation metrics: top-1 accuracy, Recall@3, and mean reciprocal rank.
- Added CLI: `scripts/benchmark_knowledge_retrieval.py`.
- Current benchmark: **17/17 top-1**, **17/17 Recall@3**, **MRR 1.0**; no failures.
- Advisor prompt now provides an explicit allowlist of source IDs and requires bracketed citation form `[source_id]`.
- Advisor post-validates bracketed citations against the retrieved allowlist and rejects fabricated/unsupported source IDs.
- Tests verify unsupported citation rejection and registered citation acceptance.
- Latest focused gate across knowledge, advisor, and dashboard modules: **47 passed in 18.12 seconds**.
- Retrieval benchmark: PASS; registry validator: PASS; full `compileall`: PASS.


## Step 4 — Citation scope and final regression closure (2026-12-25)

- Tightened the source allowlist to include only source IDs actually rendered inside the bounded context sent to the model. Retrieved-but-truncated source records cannot be cited.
- `ResearchAdvice` now separately exposes `cited_source_ids` in first-appearance order, distinct from all available `source_references`.
- Added an AST architecture-boundary test ensuring the knowledge package does not import trading, risk, strategy, market-feed service, or collector modules.
- Latest focused suite including dashboard tests and the architecture boundary: **49 passed in 12.94 seconds**.
- Final full repository regression after all code/test changes: **2,198 passed in 627.15 seconds** (exit code 0).
- `compileall -q app tests scripts`: passed.
- `git diff --check`: passed. Git emitted line-ending normalization warnings only; no whitespace errors.
- Custom trailing-whitespace scan across all Phase G files: zero issues.
- Final Shadow DB read-only verification: SHA-256 unchanged at `2f6db1817aeb75ec1362ad947a4929f7800b8bf31485cf61e1756b5ca26fe3c9`; integrity `ok`; zero FK violations; 1,614 rows and 3 manifests.
