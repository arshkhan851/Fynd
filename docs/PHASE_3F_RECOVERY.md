# Phase 3F recovery checkpoint — 13 December 2026

Base commit: `cddec38c1f2ad7ca918e36e90ab916bb7b82bd68`. Recovery is **not complete**.

## Confirmed diagnosis

At inspection, ports 3000, 8000 and 5432 had no listeners. The existing development
container had stopped normally (exit 0; no OOM). With explicit owner approval,
only `fynd-db-1` was started. It is now running and healthy with its original ID
`c984ac7d2a3a71b0338d29f0606cfdb1dce2804b02e882724be347b4600ef628`
and named volume `fynd_fynd_postgres_data` preserved.

Existing PostgreSQL logs contained `column competitions.publication_state does not exist`.
Both catalog queries use that column. Raw logs were not printed; only fixed-pattern
matches were reported. A read-only transaction through the exact container confirmed:

- `current_database()` = `fynd`; `transaction_read_only` = `on`.
- `alembic_version` = `f82a6c1d903e`.
- Of `is_published`, `publication_state`, `revision`, only `is_published` exists.
- `auth_rate_limit_counters` exists; lifecycle request/event tables do not.
- Transaction ended with `ROLLBACK`. No records or schema were changed.

This confirms a development schema mismatch causing the earlier catalog query
failure. It does not identify the earlier authentication 503. The backend is
currently stopped, its original response body is unavailable, and its effective
HMAC/provider configuration has not been inspected. No missing key is asserted.

## Migration approval required

No migration ran. The exact pending chain is:

| Revision | Changes | Existing-data impact / downgrade |
| --- | --- | --- |
| b6e2a4c91d73 | Nullable registry source ID/index; evidence review event table/indexes | Existing sources remain with null IDs; downgrade discards new provenance/event data |
| d3a91b6f47c2 | Scheduling state table, checks and lease index | No existing-data backfill; downgrade discards scheduling cursors |
| e4f72a9c610b | Publication state/revision columns, constraints, lifecycle request/event tables/indexes | Backfills publication state from existing is_published and initializes revision zero; downgrade loses lifecycle history/revisions and unpublishes cancelled/removed rows |

Upgrades preserve competition records but acquire DDL locks and the last migration
updates existing publication metadata. Downgrades exist but are not lossless.
Approval is needed for this exact chain through the guarded runner, subject to
its explicit target and live identity checks. Do not use raw Alembic or bypass
preflight if configuration is unavailable.

## Safe changes implemented

- `app/diagnostics.py`: logs constant operation, exception class and validated
  five-character SQLSTATE only; no message, traceback, SQL, parameters or URL.
- Catalog/list/detail/database-health handlers now log sanitized failure metadata.
- Auth rate-limit, provider construction and delivery catches log their stage.
  Rate-limit SQLAlchemy failures log SQLSTATE before conversion to a domain error.
- Public error responses and authentication behavior remain unchanged.
- Homepage availability now requires successful catalog and category requests;
  API liveness alone cannot produce a healthy catalog indicator.
- Added focused safe-log/API failure tests and frontend availability tests.

No temporary diagnostics remain. No credentials, security guards, migrations,
discovery implementation or unrelated working-tree files were changed.

## Newly executed checks

Backend commands run from `apps/api` with `PYTHON_DOTENV_DISABLED=1`, using
`.\.venv\Scripts\python.exe -B -m pytest -q ... -m 'not integration'`:

1. **91 passed**, exit 0: `test_runtime_diagnostics.py`, `test_auth_router.py`,
   `test_auth_email.py`, `test_auth_rate_limit.py`, `test_auth_service.py`,
   `test_auth_dependencies.py`, `test_auth_email_delivery.py`.
2. **613 passed**, exit 0: `test_discovery_registry.py`, `test_discovery_execution.py`,
   `test_discovery_pipeline.py`, `test_discovery_orchestration.py`,
   `test_discovery_extraction.py`, `test_discovery_candidates.py`,
   `test_discovery_persistence_authorization.py`, `test_discovery_worker.py`,
   `test_discovery_worker_protocol.py`, `test_discovery_supervisor.py`,
   `test_discovery_runtime.py`, `test_discovery_evaluation.py`,
   `test_discovery_ollama.py`, `test_integration_database_guard.py`,
   `test_migration_safety.py`, `test_competition_change_foundation.py`,
   `test_review_date_precision.py`, `test_review_router.py`.
3. **29 passed**, exit 0: `test_discovery_extraction_persistence.py`,
   `test_discovery_observation_persistence.py`, `test_discovery_kaggle_evaluation.py`,
   `test_auth_rate_limit_cleanup_cli.py`.

Total: **733 backend tests**, using mocks, unbound sessions, local worker fixtures
and in-memory SQLite where existing tests require it. This is not PostgreSQL
integration evidence. No live email, discovery or model call was made.
The full PostgreSQL persistence/lifecycle suites and browser E2E were not run:
they require data writes and/or a migrated isolated test instance. No replacement
database was created and guards were not bypassed.

An intermediate new-test run had 2 failures because TestClient's default client
hostname was rejected before provider evaluation. Setting the fixture client to
a valid loopback address fixed the test setup; the final 91-test run passed.
Targeted Ruff initially found formatting/import issues in the new test, all corrected.

Frontend commands from `apps/web`, all exit 0:

```text
npm run lint
npx tsc --noEmit --incremental false
npm test -- --reporter=dot
node node_modules/next/dist/bin/next build
```

Unit result: **90 passed across 13 files**. Build used
`NODE_OPTIONS=--import file:///E:/projects/Fynd/apps/web/e2e/no-dotenv.mjs`
to prevent local dotenv reads. This build validates compilation, not connection
to the stopped API. Existing Vitest, Starlette/httpx and Alembic deprecation
warnings were not suppressed.

Targeted Ruff passed for diagnostics, main, auth router/rate-limit and the new
test. Python `compile()` passed for those five files. `git diff --check` passed.

## Product state and manual QA after approval

Current state: development PostgreSQL healthy; backend/frontend not started by
this task. Catalog cannot work with the verified old schema. Authentication root
cause remains unknown. Organizer/admin/saved workflows exist and have offline
coverage, but no new live acceptance claim is made. Discovery permissions remain
unchanged; offline Kaggle fixtures do not authorize live collection.

After approved migration and explicit configuration are available:

1. From `apps/api`: `.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload`.
2. From `apps/web`: `npm run dev`. Ensure the configured public API origin matches
   the backend and does not contain credentials. Do not expose secret values.
3. Open `http://localhost:3000/`; catalog/category GETs should return 200 with
   valid existing data or a genuine empty result. Verify pagination/search/filters.
4. Open an existing `/competitions/<id>`; check dates, eligibility and source links.
5. Only with email-send authorization, use `/login` and the real delivered link;
   then verify `/submissions`, `/submissions/changes`, `/saved-opportunities`, logout.
6. With an existing authorized admin, check `/admin`, `/admin/changes` and review
   queues. Approval/rejection tests write data and require separate appropriate
   test-data authorization; do not use persistent owner data as disposable fixtures.

No accounts, competitions or credentials were fabricated. No real auth POST was
sent. None of these future live manual steps is represented as executed.

Pre-existing Kaggle/discovery modifications and untracked work were preserved.
No staging, commits, pushes or destructive Git operations occurred.
