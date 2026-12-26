# ATLAS Phase G — Step 6: Source Freshness and Provenance Audit

Date: 2026-12-25
Status: Implemented; source registry validation and focused tests passed.

## Objective

Distinguish source URL reachability from substantive evidence quality, record exactly what was verified, and expose unverified registry items without silently assuming they are current.

## Changes

- Added verification metadata to 21 sources whose exact URLs were opened directly:
  - last_verified_at: 2026-12-25
  - verification_status: reachable
  - verification_method: direct_page_open
  - verification_scope: URL reachability and page identity only
- Initially left 30 source records without a verification date. Steps 10–13 later verified 21 additional official/regulator/exchange/academic/publisher pages; 9 records remain unknown, not unavailable.
- Added scripts/audit_knowledge_sources.py:
  - deterministic as-of date support;
  - configurable stale threshold (default 180 days);
  - current, unknown, stale, needs-review, and invalid-future-date statuses;
  - publisher/domain concentration counts;
  - explicit limitations for reachability, claim-level support, and source independence.
- Added scripts/mark_phase_g_sources_verified.py as an idempotent metadata update script.
- Added two tests for freshness classification and disclosure of verification scope.

Run:

```powershell
& .\.venv\Scripts\python.exe scripts\audit_knowledge_sources.py --as-of 2026-12-25
```

## Initial audit result

| Status | Sources |
|---|---:|
| Current page reachability verified (after Step 13) | 42 |
| Verification date unknown (after Step 13) | 9 |
| Stale | 0 |
| Needs review | 0 |
| Invalid future date | 0 |

## Interpretation constraints

- A page opening successfully proves only that the URL resolves and the page identity is consistent with the registry metadata.
- It does not prove that the publication supports every statement in the linked knowledge entry.
- Publisher/domain concentration is descriptive, not a measure of independence.
- A source with unknown status has not been checked in this audit; it must not be labelled broken or stale.
- A 180-day freshness threshold is an operational flag, not a universal validity rule. Static methodology papers and rapidly changing API docs need different review cadences.

## Next review queue

Prioritize the 9 sources with unknown verification status, especially venue API docs, market-data definitions, empirical papers, and book/publisher references. Then perform claim-level source mapping for the eight Step 4 and four Step 5 knowledge entries.

## Safety decision

**Advisory-only. Execution authority: none.**
