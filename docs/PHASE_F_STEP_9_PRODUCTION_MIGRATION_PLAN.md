# Phase F — Step 9: Production Shadow Migration Plan

Status: **design only — not applied**
Date: 2026-12-24
Target considered: `data/derivatives/funding_history_v2.sqlite`

## 1. Decision and scope

The Step 8 prototype proves the persistence behavior on temporary databases.
It is not the production schema. The production migration should attach source
evidence directly to the existing `funding_rates_v2` and
`funding_partition_manifest` rows rather than create a second normalized
funding-observation table.

This document is a migration plan only. No production database was opened for
writing, no migration SQL was executed, no API was called, and no data was
ingested. The current Shadow DB remains at 1,614 rows with its original schema.

## 2. Production schema proposal

Use a new independent migration version: `funding_provenance_schema_version = 1`.
Do not alter the existing funding table, its primary key, the unique expression
index, the compatibility view, or the manifest hash contract.

### A. funding_source_batches

One row per exact provider response:
- `source_id TEXT PRIMARY KEY`
- exchange, dataset, symbol, settlement, endpoint
- requested_from / requested_to (Unix seconds; nullable only for explicitly
  unbounded requests)
- fetched_at_utc, source_channel
- response_sha256, response_byte_length
- exact `raw_response BLOB NOT NULL`
- authenticity flag fixed to false by default; scope
  `response_integrity_only`

Constraints:
- SHA-256 text length = 64.
- byte length must equal SQLite `length(raw_response)`.
- response byte length maximum: 5 MiB per batch.
- no URL/path-only representation in place of raw bytes.
- a hash verifies byte identity, not provider authenticity.

### B. funding_row_source_links

Many-to-many bridge from an existing funding event to each batch that returned it.

Columns:
`exchange, contract_type, symbol, funding_time_utc_ms, source_id`.

Primary key:
`(exchange, contract_type, symbol, funding_time_utc_ms, source_id)`.

Foreign keys:
- event key references the exact four-column primary key of
  `funding_rates_v2`, with ON DELETE RESTRICT.
- source_id references `funding_source_batches(source_id)`, also RESTRICT.

Important: the FK must target the table's actual primary key. Do not add
settlement/quote fields to the FK because the current PK does not include them.
Do not infer source links for the 1,614 legacy rows; their original response
bytes are unavailable.

### C. funding_manifest_source_links

Bridge a manifest partition to one or more source batches. The manifest's
existing `source_id` remains untouched for backward compatibility; the bridge
is authoritative for multiple retrieval batches.

Primary key:
`(exchange, symbol, dataset, time_window, source_id)`.

Foreign keys reference the full manifest primary key and source batch ID,
both with ON DELETE RESTRICT.

### D. funding_contract_snapshots

Append-only observed contract metadata:
- snapshot_id primary key
- exchange, settlement, contract name
- observed_at_utc
- raw provider contract type
- normalized contract type fixed to UNKNOWN
- effective_from_utc / effective_to_utc remain NULL
- validity_basis UNKNOWN and historical_applicability_verified = 0
- canonical metadata JSON BLOB
- optional exact raw response BLOB, SHA-256 and byte length

Do not map Gate.io direct/inverse to ATLAS contract enums in this migration.
Do not treat config_change_time as an effective-from timestamp without a
separate reviewed semantic contract.

### E. migration metadata

Create a single-row schema metadata table recording version 1 and applied time.
Do not reuse SQLite `user_version` until its current ownership/value has been
inspected and reserved.

## 3. Data migration policy

- Schema-only migration. Existing funding rows and manifest rows are not updated.
- No backfilled source IDs, raw hashes, publication times, availability times,
  or contract validity intervals.
- Existing rows retain UNKNOWN / NULL provenance fields.
- No attempt to claim historical authenticity or completeness.
- New rows may receive source links only when the exact raw response was
  captured and verified in the same ingestion transaction.

## 4. Transaction and rollout protocol

1. Stop/confirm no process is writing to the Shadow DB.
2. Record file size, SHA-256, schema inventory, row counts, FK check and
   integrity check.
3. Create a SQLite-consistent backup using SQLite's backup API while the DB is
   quiescent; hash and verify the backup before proceeding.
4. Open the target with foreign keys enabled and begin an IMMEDIATE transaction.
5. Create only the four additive evidence tables and schema metadata.
6. Verify FK targets, indexes, constraints, schema version, and
   `PRAGMA foreign_key_check`.
7. Verify all 1,614 funding rows and all three manifests are byte-for-byte
   unchanged at the logical tuple level.
8. Run `PRAGMA integrity_check`; commit only if every assertion passes.
9. Re-open read-only and repeat the validation; record post-migration hash.
10. Keep feed-service provenance ingestion disabled until a separate approval.

The migration runner must reject a database without the exact expected baseline
tables, columns, PKs, and pre-migration row counts. It must not create parent
directories or silently create a new database when the target path is wrong.

## 5. Storage and retention policy

Initial conservative policy:
- Store exact response bytes as SQLite BLOBs, maximum 5 MiB each.
- Enforce a configurable 50 MiB aggregate raw-response budget per ingestion
  run; abort the entire run before exceeding it.
- Do not auto-delete source batches or contract snapshots.
- Foreign keys use RESTRICT so evidence cannot be removed while linked.
- No compression in the first production version; hash is over the exact
  provider bytes. If compression is introduced later, retain and hash the
  uncompressed original and store compression metadata separately.
- Monitor database size, WAL size, free disk space, and backup duration.
- Before any future archival/purge policy, export a verifiable immutable
  archive and test restore/hash parity.

The 5 MiB / 50 MiB limits are proposed safety caps, not measured provider
response maxima. They must be checked against representative responses before
live ingestion is enabled.

## 6. Rollback strategy

Before any provenance ingestion:
- Stop writers.
- Restore the verified pre-migration SQLite backup, or remove only the four
  newly created empty tables and metadata inside a controlled transaction.
- Re-run integrity, FK, row-count, and hash checks.

After provenance ingestion has begun:
- Do not blindly drop evidence tables or restore an old backup, because that
  would destroy newly captured evidence.
- Prefer a forward corrective migration.
- If full restore is unavoidable, first export and verify all post-migration
  source batches, row links, manifest links, and contract snapshots, then
  restore and reconcile the export.

No rollback operation is authorized or needed at this design stage.

## 7. Go / no-go gates

Production migration remains NO-GO until all are true:
- User separately approves the exact target DB and migration.
- A production migration script exists with explicit target-path and baseline
  guards.
- The script is tested on a disposable copy of the exact Shadow schema.
- Backup restore is tested, not merely backup creation.
- SQLite version, WAL/checkpoint behavior, FK enforcement and transaction
  semantics are verified on the target environment.
- Representative raw response sizes fit the proposed limits.
- A review confirms source links point to the existing composite PK correctly.
- Full focused tests and a post-migration audit checklist pass.

Live API ingestion and cutover are separate approvals after migration.

## 8. Current state

Step 8 prototype remains isolated and tested on temporary SQLite databases.
The production Shadow database has not been migrated. The legacy DB,
`market_feed.sqlite`, and `atlas.db` remain untouched.
