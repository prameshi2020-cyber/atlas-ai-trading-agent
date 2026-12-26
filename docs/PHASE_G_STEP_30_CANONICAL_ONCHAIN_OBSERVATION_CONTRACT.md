# Phase G / Step 30 — Canonical On-Chain Observation Contract

Date: 2026-12-26

## Objective

Define a typed, immutable boundary between provider payloads, normalized analytical metrics, and downstream point-in-time research. This is a contract and validation layer only: it does not fetch provider data, persist observations, mutate market databases, or connect to trading and risk components.

## Three distinct records

1. **ProviderDefinition** records the provider's exact metric identifier, methodology revision, chain/protocol model, unit, aggregation window, timezone, entity scope, inclusion/exclusion rules, denominator, supply basis, and decimal precision.
2. **RawObservation** preserves the provider-returned numeric value and its original unit alongside network/asset identity, observation interval, event/computation/publication/retrieval timestamps, finality, freshness, revision lineage, optional block identity, PIT coverage, and quality flags.
3. **NormalizedMetric** is a derived analytical value. It retains a reference to the immutable raw observation and must carry a reviewed comparability key, explicit unit/window/denominator/supply basis, quality flags, and a separate point-in-time eligibility decision.

A normalized value never replaces the raw record. A provider revision is a new observation linked through supersedes_observation_id; historical records are not overwritten.

## Orthogonal time and quality dimensions

- Event/window time: when the measured activity belongs.
- Provider computation time: when the provider computed the metric.
- Provider publication time: when the provider made it available.
- Retrieval time: when ATLAS received it.
- PIT availability and coverage: what was knowable at a historical decision time.
- Freshness: whether the observation is stale for a particular operational use.
- Finality: whether the underlying chain state is considered final under the applicable chain/provider policy.
- Data status: observed, revised, estimated, or incomplete.

Freshness and finality are intentionally independent. A stale observation can be final; a fresh observation can still be unfinalized. Neither dimension can be inferred from the other.

## Validation and abstention rules

The pure validator rejects or flags:
- chain, provider, metric ID, unit, decimal precision, aggregation window, or timezone mismatches;
- missing/naive timestamps, invalid intervals, or provider timestamps later than retrieval;
- invalid IANA timezones, non-finite numeric values, negative block heights, or incomplete block identity;
- revised observations without revision lineage, self-superseding records, and impossible PIT coverage boundaries.

Comparisons fail closed. Equal display names, equal units, or equal metric IDs are insufficient. Two normalized series are comparable only after both have an explicit review approval and their comparability key, unit, aggregation window, timezone, denominator, and supply basis match. The key is a reviewed semantic assertion, not an automatic inference. Cross-chain active-address metrics remain non-comparable unless a separate evidence-backed equivalence review explicitly approves a common contract.

Unknown, missing, revised, stale, estimated, incomplete, or unfinalized metadata must remain visible as quality state. A consumer that requires stronger guarantees must abstain rather than silently fill gaps.

## Scope and integration boundary

app/knowledge/onchain_contract.py is a standard-library-only contract module. It is not imported by collectors, feed services, strategy, risk state, broker, or execution. No provider ingestion or persistence adapter is introduced. The atomic risk-state engine remains a separate isolated project; its persistence guarantees do not imply that this observation contract is a persistence layer.

## Verification

Focused contract tests validate mismatch detection, timestamp rules, revision lineage, independent freshness/finality, block identity, PIT coverage, and fail-closed comparability. Phase G static verification remains the acceptance gate. Full repository tests are reported only if explicitly run.


## Verification results

- Focused contract and architecture tests: **11 passed**.
- Workspace JSON parsed successfully; all four configured roots exist.
- Phase G static verification: **PHASE_G_VERIFICATION_OK**.
- Knowledge registry: 31 entries / 61 sources; no unresolved or unreferenced sources.
- Retrieval benchmark: 47/47 Top-1, Recall@3 1.0, MRR 1.0; five negative controls abstained.
- Source audit: 54 current / 7 unknown / 0 stale.
- Claim-support ledger: 37 claims, 33 reviewed; 31 supports and 4 partial-support assessments.
- Full repository test suite was not run.
