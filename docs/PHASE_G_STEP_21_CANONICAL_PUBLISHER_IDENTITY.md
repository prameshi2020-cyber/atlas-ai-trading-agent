# ATLAS Phase G — Step 21: Canonical Publisher Identity Rollups

Date: 2026-12-26
Status: Implemented; focused verification passed.

## Objective

Step 20 measured publisher-label and URL-domain concentration. It exposed a naming problem: one organization could appear under several publisher labels, causing the label-level metric to understate organization-family concentration. This step adds an explicit, evidence-backed identity layer without changing the original publisher labels or claiming that sources are independent.

## Identity registry

Added `knowledge/publisher_identity_registry.json` with three narrowly scoped groups:

| Canonical identity | Source publisher labels | Sources |
|---|---|---:|
| Binance | Binance Academy; Binance Developer Documentation; Binance Spot API Docs; Binance Support | 6 |
| Commodity Futures Trading Commission | CFTC; U.S. Commodity Futures Trading Commission | 4 |
| Glassnode | Glassnode Documentation; Glassnode Research | 2 |

The mappings are supported by official organization, documentation, and editorial-policy pages. The Binance group is explicitly an organization-family rollup: Binance Academy describes its editorial process separately, so the grouping does not imply identical editorial control. Glassnode's documentation and research pages identify the same company/platform. CFTC and its expanded name identify the same federal agency.

Only explicit aliases are grouped. All other 26 publisher labels remain distinct and are marked `unmapped`; no fuzzy matching or domain-only inference is used.

## Audit changes

`scripts/audit_knowledge_sources.py` now:

- validates the identity registry schema, unique IDs, canonical names, aliases, evidence URLs, and alias presence in `sources.json`;
- preserves the original `publisher_counts` and publisher-label concentration metrics;
- adds `publisher_identity_counts`, per-source canonical identity fields, and evidence-backed mapping details;
- reports identity-level HHI, top-three share, largest share, and mapped/unmapped coverage;
- fails closed if a registry alias is stale or ambiguous.

The domain metric remains unchanged. No acceptance threshold is applied.

## Current corpus snapshot

For 51 registered sources:

| Metric | Publisher labels | Organization-family rollup |
|---|---:|---:|
| Categories | 34 | 29 |
| HHI | 0.047290 | 0.059592 |
| Top-three share | 27.451% | 33.333% |
| Largest share | 11.765% | 11.765% |

- Explicitly mapped: 12 sources across 8 publisher labels.
- Not mapped: 39 sources across 26 publisher labels.
- Domain concentration remains: 32 domains, HHI 0.047290, top-three share 27.451%.
- Freshness snapshot: 42 current, 9 unknown, 0 stale, 0 needs-review, 0 future-dated.

The higher organization-family HHI is the intended diagnostic result: separate labels were masking concentration under common publisher umbrellas. It is not a statistical proof of dependence or independence.

## Verification

- Focused source-audit tests: **8 passed**.
- Registry and source audit: valid, 30 knowledge entries / 51 sources.
- Original publisher-label metrics preserved exactly.
- Retrieval positive/negative benchmark remains unchanged by this audit-only step.
- No production database, collector, strategy, risk, broker, execution, or dashboard behavior changed.

## Evidence references

- CFTC official Commission page: https://www.cftc.gov/About/AboutTheCommission
- CFTC official contact page: https://www.cftc.gov/Contact/index.htm
- Binance ecosystem overview: https://www.binance.com/en/about
- Binance Academy editorial policy: https://www.binance.com/en/academy/articles/editorial-policy
- Official Binance developer documentation: https://developers.binance.com/en/docs/introduction
- Official Binance Spot API documentation repository: https://github.com/binance/binance-spot-api-docs/blob/master/README.md
- Glassnode documentation introduction: https://docs.glassnode.com/
- Glassnode company page: https://glassnode.com/about

## Safety

**Advisory-only. Execution authority: none.** This is an offline registry/audit enhancement. No live URL capture, source download, database write, collector, strategy, risk, broker, or execution change was made.
