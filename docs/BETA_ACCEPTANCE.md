# Controlled beta acceptance

Beta acceptance requires executed journeys against a fresh guarded disposable
PostgreSQL instance. Offline tests alone do not establish beta readiness.

## Required gates

- Authorized acquisition: replay a source fixture through ingestion twice; the
  second run creates no additional competition or source rows. Exercise malformed
  records and partial failures without publishing any candidate automatically.
- Evidence review: an administrator sees source identity, excerpt, current
  canonical value and revision; acceptance changes only the intended field.
  A stale revision returns a conflict with no partial writes. Anonymous and
  non-admin decisions fail without writes.
- Publication: only a reviewed listing with required facts becomes publicly
  visible. Rejected evidence and unresolved duplicates cannot silently publish.
  Verify correction, cancellation, removal and restoration independently.
- Duplicates: exact-source repeat ingestion is idempotent. Similar listings from
  different URLs must be reviewable before claiming cross-source deduplication.
- Students: search and filter results agree with detail pages and publication
  visibility. Saved items persist after refresh; removed listings communicate
  unavailability. Verify empty, loading, error and retry states.
- Recovery: inject persistence failure and prove rollback in PostgreSQL; restart
  an interrupted worker and prove lease recovery and stale-worker fencing.
- Mobile: execute owner, admin and student journeys at a narrow viewport with
  keyboard-accessible controls and no horizontal overflow.

## Current beta work

The evidence-detail contract now exposes `competition.revision` and
`competition.publication_state`. Clients must use the displayed revision as
`expected_revision` when accepting evidence and reload on conflicts. Evidence
acceptance does not itself authorize publication.

Verified offline: review-router tests, including actual detail-service response
serialization with revision and publication state. Database sessions are mocked;
this does not establish transaction or concurrency correctness.

Still required for this milestone: discovery review UI, publication and duplicate
review journeys, student filter coverage, failure recovery acceptance, and the
complete disposable-database/browser acceptance run. Existing implementations
must be reused and verified before expanding them.

Live Kaggle execution requires source authorization; synthetic fixture success
does not grant it. No external source permissions are changed by this milestone.

## Offline check

From `apps/api`, set `PYTHON_DOTENV_DISABLED=1` in the test process and run:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_review_router.py
```

Use `docs/SETUP.md` for existing local startup commands and
`docs/MIGRATION_SAFETY.md` for explicit migration target selection. Do not run
acceptance against the development database; use the guarded disposable runner
after reviewing the exact migration revision and intended test scope.
