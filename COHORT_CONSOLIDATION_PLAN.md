# Unified Cohorts redesign plan

Date: 2026-11-26  
Branch reviewed: `feature/CaseSet_Curator`  
Status: Proposed for review. This document replaces the earlier preservation-based consolidation plan. Implementation and database resets have not been performed.

## Decision and scope

Build one entity, **Cohort**, for assembling, searching, reviewing, analyzing, and optionally publishing collections of pathology cases. Spreadsheet import, saved-search capture, search-cart selection, and set operations are ways to populate a cohort. A Teaching Set is a published view of a cohort, not another collection entity.

The user has reviewed production usage and reports that only a few users have used legacy cohorts. Those users can be informed that they may need to recreate their cohorts. Therefore:

- Existing cohort data does not require preservation in DEV or production.
- Existing DEV Case Set data also does not require preservation.
- Do not build legacy data backfills, old-to-new ID mapping, preservation comparisons, or a dual persistence system.
- Design the schema and APIs for the desired behavior, with an explicit retirement of the old feature at deployment.
- Reset scope is cohort/Case Set data and their owned infrastructure. Patient, pathology case, report, specimen, user, saved-search text criteria, and other features' independent records are outside that reset.
- Production Case Set contents, if any, have not been assessed. Identify those objects during the dependency inventory rather than assuming their existence or including unrelated data in cleanup.

This is a design and rollout plan, not an instruction to reset a running database now. No notifications have been sent.

## Verified starting point and limits

A read-only API connection check on 2026-11-26 confirmed `DB_NAME() = PIRO_DEV`. The visible tables included:

| Table | Rows at inspection | Planning implication |
| --- | ---: | --- |
| `CaseSet` | 8 | DEV contents can be discarded |
| `CaseSetCase` | 21,215 | DEV contents can be discarded |
| `CaseSetSpecimen` | 1 | DEV contents can be discarded |
| `Cohort` | 84 | Legacy design can be replaced |
| `CohortCase` | 69,311 | Legacy design can be replaced |
| `CohortPatient` | 12,248 | Legacy import design can be replaced |

`CohortCase_Delta` and `CohortCase_Preload` were also visible. These counts are a point-in-time inventory, not a requirement to migrate data. Only metadata and aggregate counts were retrieved.

The API account reported no database `VIEW DEFINITION`, database `CREATE TABLE`, or schema `ALTER` permission. Complete dependency inspection and deployment require an appropriately privileged account. The assistant has not inspected production; the report of limited production use comes from the user.

The checked-in patient-to-case procedure deletes/recreates cohort membership. Its special `0` and `-1` operations are inconsistent with each other. The new design will replace this workflow, not carry its sentinel parameters into the new API.

## Product behavior

1. **One Cohorts workspace.** Create, search within, review, combine, archive, and manage sharing from one collection interface. Show case count, patient count, review progress, source, and processing status separately.
2. **Multiple entry points.** Import MRNs/EIDs/case numbers; capture a saved search; add cases from the search cart; or combine existing cohorts. Users can add sources to an existing cohort without creating a second kind of entity.
3. **Explicit case membership.** A patient input is a source for finding cases. The cohort itself contains resolved case IDs. Patient count and case count are different measures.
4. **Snapshots by default.** Capture current matching cases. Reopening a cohort or editing its original saved search does not silently change membership. Patient-based imports also become snapshots; additional cases require an explicit refresh. Scheduled/live cohorts can be considered later.
5. **Durable review.** Include, Exclude, and Reset operate on the same stable membership record regardless of how many sources contributed the case. Excluded cases remain available for reversal. New cases begin Unreviewed.
6. **Explicit refresh.** Show proposed additions/removals before applying source changes. Retain existing decisions, order, and specimen selections. Removing one source does not remove a case still supplied by another source or explicit cart selection.
7. **Independent derived cohorts.** Union, intersection, difference, and symmetric difference create snapshots. Default operands use Included + Unreviewed, with an Included-only option. Derived cohorts start private and unreviewed, with source provenance retained.
8. **Teaching as a sharing option.** Owners can publish a cohort under a specialty. Other signed-in users receive read-only access to nonexcluded cases using existing viewer masking. Publication does not give others editing rights.
9. **Governed access.** Ownership, clinical viewing permissions, and bulk-output restrictions remain server enforced. Unifying collections does not grant bulk PHI export to ordinary users.

## Proposed schema

Use the stable explicit-membership pattern already implemented by Case Sets as a starting point, then add a proper import/source model. Reuse suitable code, but do not retain the old tables just to preserve their names or data.

| New model | Responsibility |
| --- | --- |
| `Cohort` | New identity, owner, name/description, creation/update dates, archive state, teaching settings, overall revision, processing status, and owner review position/filter. Use a new UUID identity namespace to distinguish it from retired integer cohort and Case Set IDs. |
| `CohortCase` | Exactly one row per `(CohortId, CaseId)`: stable order, membership status, Unreviewed/Included/Excluded decision, reviewer/time, and revision. Only resolved positive case IDs belong here. |
| `CohortSource` | One or more contributing sources per cohort: import, saved-search snapshot, manual selection, or set operation. Store source parameters, capture version/status, resumable job cursor, and provenance. |
| `CohortImportRow` | Original uploaded identifiers and matching outcome, linked to an import source. Distinguish matched, unmatched, ambiguous, invalid, and processing-error outcomes. Preserve duplicate input provenance without duplicating case membership. These identifiers remain protected server-side data. |
| `CohortCaseSource` | Links resolved members to contributing sources and, where relevant, import rows. Supports multiple patients/identifiers/sources leading to the same case and correct source removal. |
| `CohortSpecimen` | Selected specimen parts for a case membership, with selecting user and time. References the stable cohort/case key. |

Review state belongs directly on `CohortCase`. The earlier proposed `CohortCaseReview` table was intended to work around legacy replaceable membership rows; it is unnecessary when membership is designed correctly from the start.

Unresolved imports never occupy membership rows with null or `-1` case IDs. Their failures remain visible in import status; successful members can be reviewed, and all displays distinguish partial results from completed capture. Do not publish a partially captured Teaching Set or silently treat an incomplete capture as a completed set-operation input.

Membership removal and exclusion are different states. Removing a source can make a member inactive; exclusion is a review decision retained even if its source temporarily disappears. Re-adding a previously seen case must not silently reset its decisions or selections. Cases or specimens that later disappear from clinical sources remain represented as unavailable rather than losing review history.

Use foreign keys within the cohort-owned tables. Clinical source cleanup must not cascade into cohort review history. Specify ownership-reference behavior explicitly. One active review/order record and idempotent source application prevent duplicate memberships.

## Step-by-step implementation

### 1. Inventory dependencies and define the retirement boundary

Inspect the deployed DEV and production tables, columns, constraints, triggers, procedures, views, grants, and scheduled writers with sufficient metadata access. Identify every API/UI, Airflow, SSIS, Solr, saved-filter, extraction, and research-request dependency on old cohorts or Case Sets.

The inventory determines which objects are feature-owned and disposable, and which consumers need updates. Retain independent extraction/research snapshots; remove or mark obsolete source links without cascading deletion. If production Case Set data exists, establish its disposition explicitly as part of this inventory.

**Done when:** The reset has an exact object/dependency list and no unrelated feature data is included.

### 2. Finalize the schema and membership contract

Specify the new tables, UUID identities, revisions, source lifecycle, matching statuses, review states, source-removal rules, and sharing permissions. Define which operations require complete capture and how users retry or acknowledge failed input rows. Separate clinical absence from matching/service failure.

Use one versioned cohort API. Retire old integer-ID routes. Saved searches referencing old cohort IDs must show a clear request to replace that filter; do not silently remove the filter and broaden the search. Preserve other saved-search criteria.

**Done when:** Every source, including repeated/overlapping imports, produces one stable case membership and predictable review behavior.

### 3. Build the new storage and cohort service

Create versioned fresh-install SQL and a scoped replacement deployment script. Stage the new schema in parallel where needed for rehearsal; this does not require writing data to both old and new schemas. Do not copy old cohort or Case Set contents.

Implement owned collection CRUD, paginated case access, capture jobs, cancellation/retry, review/resume, cart additions, specimen selection, source refresh, set operations, and teaching publication. Reuse current Case Set logic and tests where the new contract matches it. Use transactional source application and optimistic revisions; failed or concurrent jobs must not overwrite review or falsely report complete capture.

**Done when:** A fresh database supports the new entity without any legacy cohort/Case Set tables or stored procedures.

### 4. Implement imports and explicit refresh

Validate upload structure and identifiers, stage import rows, resolve identifiers through existing clinical data, and link results to stable members. Support patient identifiers resolving to several cases, duplicate inputs, ambiguous matches, partial failures, and retry without duplicated effects.

Initial capture may proceed in resumable batches. A later refresh previews the membership delta and applies it against the reviewed revision. Retained cases keep review and specimen state; newly added cases begin Unreviewed. Preserve contributions from other sources. Background matching must not silently expand snapshot membership.

**Done when:** Import, refresh, retry, and source removal cannot erase curation or confuse incomplete processing with no matching cases.

### 5. Connect search and Solr to the new entity

Publish effective membership from SQL: active, resolved cases whose review state is not Excluded, within available cohorts. Update search facets and filters to use the new UUID identity and access checks.

Use a versioned Solr cohort collection/schema or an equivalent explicit index reset and compatible field change. Old integer documents must never be interpreted as new memberships. Implement additions, removal, exclusion/reinstatement, archive, and empty-cohort publication; acknowledge only the successfully published membership revision. Concurrent changes remain queued. Define partial-failure recovery and ensure search cannot silently use an obsolete revision when membership is pending.

**Done when:** SQL and Solr agree on actual case IDs after publication, including all-excluded/empty cohorts, retries, and concurrent edits.

### 6. Build the unified interface and transition messages

Replace separate Imported Cohorts and Case Sets management with Cohorts. Integrate creation options, source/import status, review, specimens, operations, search-within-cohort, archive, and sharing. Retain Teaching Sets as a discovery/viewing screen backed by published cohorts.

Update first-party clients to the new API; maintaining old CRUD endpoints and payloads is not a requirement. Old links and saved filters must fail clearly and must not resolve to unrelated new collections. Audit Extraction Suite and other active consumers. A future chatbot should call the same service rather than own another collection model.

Prepare a notification for affected legacy cohort users before cutover, using the verified user list. Sending it is a deployment task for the responsible owner; no messages are sent as part of preparing this plan. Suggested text:

> PIRO's Cohort feature is being replaced with a unified workspace for importing, collecting, and reviewing cases. Existing cohorts will not carry over. Please retain your original input lists or search criteria in their approved storage location so you can recreate them after the upgrade. We will provide the transition date and instructions before the change.

**Done when:** All user workflows use one entity, affected users have clear transition instructions, and stale references cannot broaden or misdirect searches.

### 7. Test and rehearse the feature reset in DEV

Use synthetic fixtures to test duplicate/overlapping sources, unresolved and ambiguous imports, unavailable clinical cases, snapshot refresh, review reversal, specimen persistence, permissions, source removal, teaching visibility, and concurrent updates. Include large captures and failure/retry cases.

Test fresh install, deployment against existing legacy tables, interrupted setup, rerun protection, and missing schema permissions. The installer must not repeat a destructive reset after users create new cohorts. Use an explicit one-time reset phase and durable schema-version marker.

Run focused API, SQL Server, Angular, and browser checks. Rehearse cutover and rollback using the same deployment sequence planned for production. Old-data row preservation tests and historical ID mapping tests are no longer required; preservation of new review state and unrelated feature data remains required.

**Done when:** The unified feature runs without old tables/jobs, new workflows pass end-to-end checks, and a repeated deployment preserves newly created cohorts.

### 8. Deploy and retire the legacy objects

1. Confirm the target environment, retirement inventory, user transition notice, and tested release artifacts. Take a feature-scoped recovery snapshot or appropriate backup for deployment failures; this is operational recovery, not a data-migration commitment.
2. Stop old cohort/Case Set writers, including relevant API operations and scheduled jobs.
3. Apply the scoped replacement schema and deploy the new API, UI, and workers together. Use a schema-capable account.
4. Switch the cohort search index to the new identity/schema and retire stale documents. Invalidate old cohort references explicitly, retaining other saved-search criteria and other features' independent data.
5. Verify cohort creation/import, review, specimens, search, teaching access, and source refresh. Open the feature to users with empty new collection storage.
6. Retire old tables, views, procedures, grants, indexing paths, and active setup references after dependency checks. Keep the retirement step separate from normal startup and routine upgrades.

Before accepting new writes, rollback can restore the prior feature schema/application/index from the tested recovery point. Once new cohorts exist, pause affected writes and use a tested reconciliation or forward-repair path; a blind rollback could discard new work. A whole-database restore must account for unrelated features' intervening writes.

**Done when:** Users can create new cohorts, all active consumers use the new model, and legacy code cannot mutate the new membership tables.

## What happens to the existing tables?

| Existing object | Final decision |
| --- | --- |
| DEV `CaseSet`, `CaseSetCase`, `CaseSetSpecimen` | Retire without migrating contents. Remove dependent child objects before their parents. |
| Legacy `Cohort`, `CohortCase`, `CohortPatient` in DEV and production | Replace without data migration. New tables may reuse selected names only after old writers and schema assumptions have been retired. |
| `CohortCaseReview` from the previous plan | Do not introduce it; put review state on the new stable `CohortCase`. |
| `CohortCase_Delta`, `CohortCase_Preload`, and old cohort procedures/views/jobs | Retire feature-owned objects after updating their consumers; do not keep an old pipeline writing to the replacement schema. |
| Production `CaseSet*`, if present | Identify dependencies and confirm disposition during inventory; DEV observations do not establish production state. |
| Clinical tables and other features' independent records | Outside the feature reset. |

The redesign no longer has to preserve legacy collection storage. The remaining engineering work is the new membership/source model, durable review, reliable imports, coherent search indexing, and a clear transition for users.
