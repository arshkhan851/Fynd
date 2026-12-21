# Phase 3F controlled QA evidence (2026-12-21)

Checkpoint: `main`, `b5d7c01b2afb9252673ea7656b6f50110e4009de` plus the
uncommitted test-infrastructure changes described here. No application behavior,
models, historical migrations, or production authorization were changed.

## Supported commands

Run from `apps/api` using the existing virtual environment:

```powershell
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision a619d34e7b20 --suite phase3f --timeout-seconds 1200
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision a619d34e7b20 --suite browser --timeout-seconds 1200
```

The default `--suite persistence` retains the original single-suite behavior.
`phase3f` permits exactly the three authentication integration modules,
`test_discovery_persistence.py`, and `test_discovery_persistence_authorization.py`.
The last module is offline authorization coverage, not a PostgreSQL isolation test.
Unknown suite/module selections are rejected. Every module runs in a separate
contained pytest process; failures stop later modules, without an automatic retry.
Only fixed test outcomes are displayed; parameter values and failure bodies are
suppressed. Inspect a failure safely before authorizing a subsequent attempt.

Both modes use the same ownership, runtime storage and guarded migration checks.
The runner supplies explicit temporary configuration with dotenv disabled; it
never reuses development credentials. Browser mode uses the mock mailbox and
only the lifecycle spec. Its worker does not create or remove Docker resources,
run migrations, or invoke unrelated regressions. Its descendants remain inside
the outer runner's Job Object until termination is independently verified.

## Offline evidence

- Focused runner, migration safety, integration guard and discovery authorization:
  365 passed, 13 existing Alembic `path_separator` deprecation warnings, exit 0.
- Ruff check and format check: passed on all three changed Python files.
- Python compilation via `compile` (no bytecode files): passed.
- TypeScript: `npx tsc --noEmit --incremental false`, exit 0.
- PowerShell mount/storage tests: passed, exit 0.
- PowerShell bounded-process tests with both descendant switches: passed, exit 0.
- Earlier checkpoint frontend lint and Vitest (113 tests), and authentication
  offline backend (70 tests) are prior evidence, not newly executed here.

New tests cover explicit selections, unknown selections, each stage failing
without later execution, cleanup invocation, browser success-marker validation,
worker identity/start/build/test failure paths, exact browser command scope,
containment prerequisite, and suppression of parameter/failure-body output.
Existing process-tree, ownership, timeout and cleanup-withheld tests remain active.

## PostgreSQL evidence

Command above with `--suite phase3f`: exit 0. Prepare/create/start/runtime identity,
exact guarded migration and all selected suites passed:

| Suite | Passed |
|---|---:|
| Authentication token lifecycle | 3 |
| Authentication rate limiting | 21 |
| Authentication email-delivery reservations | 10 |
| Discovery persistence | 24 |
| Discovery authorization (offline) | 13 |
| Total | 71 |

No skipped tests were accepted. This is actual disposable PostgreSQL evidence for
58 integration cases, plus 13 offline authorization cases.

- Project: `fynd-persistence-52e77295adbb423589b947cdb8c5835f`
- Container: `32f17c5573fbe1ea4a22e340b77fce3d9e85f568481a1df2a8efb9140b3bb74e`
- Network: `6bbc3fc798d344489062f2875a2bbc77f2e9e11a1d09c979a9b18ea60d82f402`
- Revision: `a619d34e7b20`.
- Runtime verifier passed loopback binding, exact identity, actual PostgreSQL
  configuration/data-directory tmpfs and absence of persistent mounts.
- Cleanup passed exact ownership-checked removal and empty project container,
  network and volume checks. No development database was accessed.

## Real Resend evidence

**NEEDS MANUAL VERIFICATION.** Prior manual success was reported by the user,
but no independently auditable delivery artifact was available in the inspected
non-secret project documentation. Mocked transport and reservation tests do not
establish Resend delivery. No real email was sent during this task.

Safe future procedure, requiring explicit authorization for one recipient/send:

1. The operator verifies the intended non-production deployment and sender/domain
   ownership without sharing credentials or environment files.
2. Authorize exactly one sign-in request to an eligible consenting test recipient;
   do not retry ambiguous responses. Record UTC time and HTTP status only.
3. In the provider dashboard, record the message ID, delivery event/status and
   timestamp. Redact recipient addresses and all sensitive metadata. An API
   acceptance response alone is not delivery confirmation.
4. The recipient confirms receipt and opens the link privately; never record the
   token/full URL, cookies or session ID in logs, screenshots or reports.
5. Verify authenticated account, refresh persistence, logout and revocation. Keep
   only sanitized statuses and the provider delivery evidence.
6. Do not call the requirement complete until the evidence has been reviewed.

## Limitations

Offline mocks do not prove Docker isolation. Live success applies only to these
runs and selected suites, not all PostgreSQL modules. Windows synchronous OS calls
can overrun nominal deadlines; fail-closed containment still governs resource
cleanup. A forcibly killed outer runner may require manual ownership verification.
Browser acceptance is Chromium only. No live external discovery was performed.

## Browser evidence

The `--suite browser` command above exited 0. Prepare, create, start, runtime
verification, exact migration and browser stages all passed. The worker requires
all 8 expected cases, with zero unexpected, skipped or flaky cases before emitting
its success marker. Production Next build and loopback server readiness passed.

The 8 scenarios cover owner authentication/correction and refresh; administrator
approval/public search; rejection; stale revision conflict; saved cancellation,
removal and restoration; unauthorized/private access; responsive mobile review;
and logout with original-cookie replay proving server revocation.

- Project: `fynd-persistence-d92957f1044b49a29a76919ccc93cc93`
- Container: `4303e6e801670a155dc5315eef24e47305cd51f4586b5698937694d7df72a8f8`
- Network: `828ed19817d7d42b85528711d800524881c1d3aa8686b465e8d27305f0781b59`
- Exact resource cleanup passed, including no remaining project volumes.
- Only the in-memory mailbox was used. No Resend connection or real send occurred.

## Acceptance

| Requirement | Status |
|---|---|
| Frontend validation | COMPLETE |
| Backend offline validation | COMPLETE |
| Authentication offline validation | COMPLETE |
| PostgreSQL persistence verification | COMPLETE |
| PostgreSQL authentication integration | COMPLETE |
| Discovery persistence integration | COMPLETE |
| Migration safety | COMPLETE |
| Database identity guards | COMPLETE |
| Browser E2E lifecycle | COMPLETE |
| Resend live delivery | NEEDS EVIDENCE |
| Cleanup and isolation | COMPLETE |
| Operational documentation | COMPLETE |

**NOT READY TO CLOSE PHASE 3F**: independently auditable real-delivery evidence
remains outstanding. This verdict does not invalidate the successful isolated QA.

## Exact offline commands

From `apps/api` (dotenv explicitly disabled in the invoking process):

```powershell
$env:PYTHON_DOTENV_DISABLED='1'
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/test_persistence_verification.py tests/test_integration_database_guard.py tests/test_migration_safety.py tests/test_discovery_persistence_authorization.py
.\.venv\Scripts\python.exe -B -m ruff check app/persistence_verification.py tests/test_persistence_verification.py tests/run_lifecycle_e2e.py
.\.venv\Scripts\python.exe -B -m ruff format --check app/persistence_verification.py tests/test_persistence_verification.py tests/run_lifecycle_e2e.py
.\.venv\Scripts\python.exe -B -c "from pathlib import Path; files=['app/persistence_verification.py','tests/test_persistence_verification.py','tests/run_lifecycle_e2e.py']; [compile(Path(p).read_bytes(),p,'exec') for p in files]; print('Compilation passed: 3 files')"
```

From the repository root:

```powershell
powershell -NoProfile -NonInteractive -File scripts/test_bounded_process.ps1 -TestDescendantTimeout -TestDescendantOutlivesRoot
powershell -NoProfile -NonInteractive -File scripts/test_verify_test_postgres_mountinfo.ps1
git diff --check
```

From `apps/web`: `npx tsc --noEmit --incremental false`.
All commands above exited 0. The initial offline run passed 358 tests; after the
additional worker-path tests, the final run passed 365 tests in 19.92 seconds.
Ruff formatting was applied only to the three changed Python infrastructure/test
files before validation. Git reported LF/CRLF conversion warnings, not whitespace
errors. No dependencies were installed and no files were staged or committed.

Final targeted frontend lint: `npx eslint e2e/lifecycle.spec.ts` from `apps/web`,
exit 0. Independent final Docker metadata checks, restricted to each recorded
project label, returned no containers (including stopped), networks or volumes:

```powershell
$projects = @('fynd-persistence-52e77295adbb423589b947cdb8c5835f','fynd-persistence-d92957f1044b49a29a76919ccc93cc93')
foreach ($project in $projects) {
  docker --context desktop-linux ps -aq --filter "label=com.docker.compose.project=$project"
  docker --context desktop-linux network ls -q --filter "label=com.docker.compose.project=$project"
  docker --context desktop-linux volume ls -q --filter "label=com.docker.compose.project=$project"
}
```

Each Docker listing exited 0 with empty output. No broad cleanup was performed.
Final branch and HEAD remained unchanged. Only the five intended tracked files
and this new evidence document differ; protected directories remain untracked and
uninspected. Staging area is empty. Disposable application processes were contained
and terminated before resource cleanup; unrelated services were not touched.
