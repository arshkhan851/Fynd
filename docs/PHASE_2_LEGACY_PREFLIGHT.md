# Phase 2 Duplicate Detection V1 — Read-Only Legacy Database Preflight

Run this preflight **before** applying Alembic revision `e7a41d8c2b93` (`down_revision = c2f47a91d650`) to any staging or production database.

> **Safety rules**
> - Execute inside a **read-only transaction** with a short `statement_timeout`.
> - Never run mutations or automatic repairs as part of preflight.
> - Do not paste raw rows containing private user emails, secrets, or sensitive descriptions into shared tickets or evidence files; record aggregate counts and non-secret IDs only.
> - This procedure has **not** been executed against the development database.

## 1. Execution wrapper

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '5000ms';

-- Run checks 2.1 through 2.7 below.

ROLLBACK;
```

## 2. Read-only checks

### 2.1 Alembic head check
Expected: exactly one row with `version_num = 'c2f47a91d650'` (pre-upgrade) or `'e7a41d8c2b93'` (post-upgrade).

```sql
SELECT version_num
FROM alembic_version;
```

### 2.2 Existing `duplicate_candidates` state distribution
Expected: all states belong to `('pending', 'confirmed_same', 'confirmed_distinct', 'deferred')` prior to `e7a41d8c2b93`. Any unexpected value will fail `ck_duplicate_candidates_review_state`.

```sql
SELECT review_state, count(*) AS row_count
FROM duplicate_candidates
GROUP BY review_state
ORDER BY review_state;
```

### 2.3 Existing `duplicate_decision_events` actions and legacy `NULL` schema versions
Prior to `e7a41d8c2b93`, the `event_schema_version` column does not exist; after upgrade, all pre-existing rows must remain `event_schema_version IS NULL` and new inserts must satisfy `ck_duplicate_decision_new_schema_v1`.

Pre-upgrade query:

```sql
SELECT action, count(*) AS row_count
FROM duplicate_decision_events
GROUP BY action
ORDER BY action;
```

Post-upgrade audit query (run **only after** `e7a41d8c2b93` is applied):

```sql
SELECT event_schema_version, action, count(*) AS row_count
FROM duplicate_decision_events
GROUP BY event_schema_version, action
ORDER BY event_schema_version NULLS FIRST, action;
```

### 2.4 Potential constraint violations on `duplicate_decision_events`
Must return `0` rows before upgrade (otherwise `ck_duplicate_decision_result_revisions` or `ck_duplicate_decision_action` will reject the migration).

```sql
SELECT count(*) AS invalid_legacy_events
FROM duplicate_decision_events
WHERE action NOT IN ('confirmed_same', 'confirmed_distinct', 'consolidated', 'reversed')
   OR resulting_a_revision <> expected_a_revision + 1
   OR resulting_b_revision <> expected_b_revision + 1;
```

### 2.5 Unambiguous vs. ambiguous consolidation backfill candidates
`e7a41d8c2b93` sets `duplicate_candidates.active_consolidation_event_id` **only** when a pair has:
1. Exactly **one** unreversed `confirmed_same` or `consolidated` event, **and**
2. Exactly **one** direct redirect between `competition_a_id` and `competition_b_id` with the target unredirected (`duplicate_of_id IS NULL`).

Inspect aggregate counts before upgrading:

```sql
WITH unreversed AS (
    SELECT e.id, e.candidate_a_id, e.candidate_b_id
    FROM duplicate_decision_events e
    WHERE e.action IN ('confirmed_same', 'consolidated')
      AND NOT EXISTS (
          SELECT 1
          FROM duplicate_decision_events r
          WHERE r.action = 'reversed'
            AND r.consolidation_event_id = e.id
      )
),
pair_counts AS (
    SELECT candidate_a_id, candidate_b_id, count(*) AS unreversed_count
    FROM unreversed
    GROUP BY candidate_a_id, candidate_b_id
)
SELECT
    pc.unreversed_count,
    count(*) AS pair_count,
    count(*) FILTER (
        WHERE (a.duplicate_of_id = b.id AND b.duplicate_of_id IS NULL)
           OR (b.duplicate_of_id = a.id AND a.duplicate_of_id IS NULL)
    ) AS eligible_for_backfill,
    count(*) FILTER (
        WHERE NOT (
            (a.duplicate_of_id = b.id AND b.duplicate_of_id IS NULL)
            OR (b.duplicate_of_id = a.id AND a.duplicate_of_id IS NULL)
        )
    ) AS ambiguous_or_unlinked
FROM pair_counts pc
JOIN competitions a ON a.id = pc.candidate_a_id
JOIN competitions b ON b.id = pc.candidate_b_id
GROUP BY pc.unreversed_count
ORDER BY pc.unreversed_count;
```

### 2.6 Redirect chains, self-redirects, and orphaned consolidation references
Any non-zero count indicates ambiguous legacy data requiring manual review before enabling Phase 2 writes.

```sql
-- Self-redirects (must be 0)
SELECT count(*) AS self_redirects
FROM competitions
WHERE duplicate_of_id = id;

-- Multi-hop redirect chains (must be 0 under single-hop v1 contract)
SELECT count(*) AS redirect_chains
FROM competitions child
JOIN competitions parent ON parent.id = child.duplicate_of_id
WHERE parent.duplicate_of_id IS NOT NULL;

-- Active redirect with no unreversed consolidation event (review manually)
SELECT count(*) AS redirects_without_active_event
FROM competitions c
WHERE c.duplicate_of_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1
      FROM duplicate_decision_events e
      WHERE e.action IN ('confirmed_same', 'consolidated')
        AND (
            (e.competition_a_id = c.id AND e.competition_b_id = c.duplicate_of_id)
            OR (e.competition_b_id = c.id AND e.competition_a_id = c.duplicate_of_id)
        )
        AND NOT EXISTS (
            SELECT 1
            FROM duplicate_decision_events r
            WHERE r.action = 'reversed'
              AND r.consolidation_event_id = e.id
        )
  );
```

### 2.7 Ordered pair integrity and candidate score bounds
Must return `0` rows before upgrade.

```sql
SELECT count(*) AS malformed_pairs
FROM duplicate_candidates
WHERE competition_a_id <= 0
   OR competition_b_id <= competition_a_id
   OR score < 0
   OR score > 1;
```

## 3. Go / No-Go criteria

- **GO:** single Alembic head `c2f47a91d650`; zero invalid legacy states/events/revisions; zero self-redirects or redirect chains; zero malformed pairs; any `ambiguous_or_unlinked` rows documented for manual review (they safely remain `active_consolidation_event_id = NULL`).
- **NO-GO:** unexpected Alembic revision, non-zero invalid legacy events, redirect chains, or malformed pairs. Stop and resolve through an explicitly approved maintenance procedure — never weaken migration constraints.

## 4. Rollback safety reminder

Downgrading from `e7a41d8c2b93` back to `c2f47a91d650` succeeds **only** when zero v1 history exists (`event_schema_version = 1`, `duplicate_authorization_epochs`, `duplicate_assessment_changes`, `competitions.assessment_revision > 0`, `duplicate_candidates.review_revision > 0`, new review states, or multiple consolidations per pair). Otherwise the migration raises `Refusing destructive downgrade of duplicate detection v1 history`.
