# Lifecycle browser acceptance

The production API and Next frontend are exercised together against a **new**
PostgreSQL 17.6 Compose project on each run. Never point this harness at an existing
database. It requires Windows Docker Desktop's local `desktop-linux` context and
an already present `postgres:17.6` image. It does not pull images.

From `apps/web`, install the locked development dependencies with `npm ci`, then
`npx playwright install chromium`. From the repository root run:

```powershell
.\apps\api\.venv\Scripts\python.exe -B apps/api/tests/run_lifecycle_e2e.py
```

The harness allocates loopback ports, generates temporary credentials in memory,
verifies project/container identity, health, the actual data-directory tmpfs and
absence of persistent mounts. It sets the explicit `FYND_MIGRATION_*` identity,
`FYND_TEST_DATABASE_URL`, `FYND_TEST_PG_HOST_PORT`, `FYND_TEST_PG_SERVER_ADDR` and
`FYND_TEST_PG_SERVER_PORT`. The guarded migration runner checks live identity before
applying existing migrations. No development database configuration is reused.

It runs the relevant backend regression/concurrency tests before seeding browser
fixtures; builds Next; starts both servers on loopback; and executes Playwright.
The frontend receives `API_BASE_URL`; the API receives the matching `CORS_ORIGINS`.
`FYND_E2E_WEB_URL`, `FYND_E2E_API_URL` and a random `FYND_E2E_KEY` are harness-only.
Next is preloaded with `e2e/no-dotenv.mjs` to prevent reading local dotenv files.
The API uses `PYTHON_DOTENV_DISABLED` and the already verified explicit URL.

`tests/e2e_app.py` is **never a deployment entry point**. It replaces only email
transport with an in-memory inbox, seeds three test accounts and one approved
listing, and provides key-protected test setup routes. Browser sign-in goes through
the real request-link and verification endpoints and real HttpOnly session cookies.
The revision-advance setup route represents another canonical writer using the
shared mutation context; it does not mock an approval or a conflict response.
Do not expose this app beyond loopback or use it with a non-disposable target.

The browser scenarios cover correction, before/after review, approval, rejection,
real stale-revision conflict, cancellation, removal, restoration, search/category
filtering, saved tombstones, ownership, admin authorization and session loss.
External browser requests are blocked. No source collection or model inference runs.
Trace/video are disabled to avoid recording magic links. The final mobile screenshot
contains fixture listing data only and is saved under ignored `apps/web/test-results`.

Servers and only the exact Compose project are removed in `finally`, including on
test failure. Cleanup checks for remaining project containers, networks and volumes.
If the harness process itself is forcibly terminated, cleanup is not guaranteed:
record the printed project identity and inspect that exact project before any removal.

Separate frontend checks: `npm run lint`, `npx tsc --noEmit --incremental false`,
`npm test -- --reporter=dot`. The harness runs a production build with its explicit
API endpoint; standalone builds must receive the intended `API_BASE_URL` in process
environment. Client workspace pages currently embed that URL at build time, so a
deployment must rebuild when the endpoint changes. Use HTTPS for non-loopback
deployments; secure-cookie flags are never weakened by the tests.

Limitations: Chromium acceptance is not cross-browser or assistive-technology
certification. External email delivery is deliberately not tested. Public data is
refetched on navigation and tab return; there is no continuous server push. Existing
dependency security advisories must be resolved separately before release.
