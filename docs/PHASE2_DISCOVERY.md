# Phase 2 discovery execution

The operational entry point is `app.discovery.runtime.execute_discovery(session_factory,
source_ids, ...)`. IDs must be an explicit unique selection of at most five sources.
Manual is the default trigger. Scheduled calls additionally require
`scheduled_enabled=True`; changing registry grants alone cannot start scheduling.
There is no background worker, automatic retry or registry-wide tick.

## Isolation and limits

`WorkerSettings` supplies explicit model settings and an optional literal Kaggle API token.
Do not pass an application environment dictionary. The supervisor constructs a fresh allowlist
containing Windows system paths, an empty temporary home/config directory, model configuration,
and only the explicitly supplied Kaggle token for Kaggle. Database, proxy, Python path and
unrelated credentials are not inherited. The token is excluded from settings repr and argv.
Lazy package exports keep database modules and dotenv loading out of the worker import chain.

Windows is required for the supervisor. It fails closed on other platforms. A stdlib-only
bootstrap waits on stdin before site/application imports. The parent assigns a Windows Job
Object before opening this gate. Closing the job terminates the worker and descendants;
assignment failure never starts discovery. Readers concurrently cap stdout/stderr and discard
diagnostics. No untrusted diagnostic text is surfaced in failure outcomes.

Configurable defaults are 120 seconds per source, 600 seconds per selected batch, 15 seconds
for startup (inside the source deadline), 2 seconds for termination/reaping, 8 MiB stdout and
64 KiB stderr. Serialized results are additionally limited to 7 MiB. Kaggle output is capped
at 50 candidates. These are operational budgets, not HTTP phase timeouts. The parent uses
monotonic time, rejects late results, and starts no further worker after the batch budget.
Timeout cleanup uses immediate Job Object termination rather than an unsupported cooperative
cancellation protocol. Unconfirmed cleanup stops the remaining batch. Database finalization
has separate 5-second lock and 10-second statement
timeouts; the worker budget is not a guarantee against a stalled database driver/connection.

Direct adapter helpers and `execute_selected_sources` remain available for controlled manual
callers and injected test clients; they do not provide process deadlines. Production scheduled
execution must use `execute_discovery`. Direct worker invocation is not environment isolation.

## Authorization and parent validation

Current registry fetch authorization is checked before claims, before launch, in the worker,
and before persistence. Scheduled use requires both declaration and explicit valid grant.
No registry permissions are changed. Revocation detected at these checkpoints discards results;
there is no continuous-revocation or detection-of-transient-revoke/regrant guarantee.

The supervisor binds protocol version, request UUID, source ID and bounded result bytes.
The parent checks adapter kind, reruns the existing grounding validator, verifies Kaggle URLs
against current registry hosts, and derives publisher/source kind from the registry. A changed
registry record is rejected. Storage and internal-review checks still run in persistence.
Candidates remain unpublished; field evidence remains pending review and canonical fields are
not automatically accepted.

## Transactions and scheduling state

All remote work runs without a parent database session. Claims commit before worker launch.
Per-source candidate persistence and schedule completion use a fresh transaction. A row lock,
run UUID, monotonically increasing generation and unexpired lease fence candidate writes.
Completion checks the token and live PostgreSQL clock again. Any persistence failure rolls back
the entire source result; failure state is recorded in a separate transaction only for a still-live
token. If recording fails, the durable claim remains available for expiry recovery.

The existing `discovery_schedule_state` table is used without a new migration. First-row creation
uses `INSERT ... ON CONFLICT DO NOTHING`; claim acquisition is a conditional `UPDATE RETURNING`.
Frequency uses the existing fixed UTC intervals (hour/24 hours/7 days/30 days), measured from the
claim's `last_attempt_at`. Failed/interrupted attempts count. Authorization denial before a claim
does not. The lease defaults to the source budget plus 30 seconds for finalization and the
termination allowance. No renewal is needed for the bounded worker: late results are rejected.

`ScheduleStore.recover(source_id)` only marks an expired claim interrupted and clears its active
token. Claim acquisition also performs this recovery but never retries within that invocation.
A later explicitly enabled invocation can claim when due. Recovery preserves the attempt cursor
and can be called for a revoked source without executing it. This is latest state, not audit history.

The legacy session-taking executor prepares the whole selected batch before opening savepoints.
It now refuses an already-active caller transaction (including an externally bound connection)
rather than commit or roll back caller work. Call it with a clean session and commit/rollback the
result afterward, or use the session-factory operational entry point. `prepare_html` and the
existing persistence function expose the same separation for callers managing their own stages.

## Verification boundary

Offline tests cover protocol validation, authorization refusal, transaction sequencing, SQL
construction, Windows process termination/descendants, environment exclusion, and regressions.
They do not establish PostgreSQL concurrency correctness by themselves.

`tests/test_discovery_schedule_postgres.py` contains guarded independent-session claim contention,
expiry/frequency/recovery, stale-worker persistence rejection, atomic completion/rollback, and
duplicate tests. Run only after explicit database-test authorization, with the existing identity
guard's required environment and an isolated database containing migration `d3a91b6f47c2`.
Neither these tests nor the implementation create/migrate schemas automatically.

## Closure verification (2026-12-02)

The guarded scheduling suite passed all 14 cases on a newly created disposable PostgreSQL
17.6 database, after the existing migrations reached `d3a91b6f47c2`. Verification covered
first/existing-row contention with independent sessions, active leases, exact expiry predicates
with an injected clock expression, recovery, stale tokens and candidate writes, authorization
denial/revocation, atomic completion, rollback, and manual caller transaction ownership.
External discovery and model calls were mocked; registry permissions were unchanged.

The complete discovery and database-guard regression selection passed 598 tests, with no
failures or skips, including real local Windows worker lifecycle tests. Ruff and compilation
passed. Application tables were checked empty after fixture cleanup. The disposable container
and its uniquely named volume are removed after verification; no development database is used.
Live source authorization remains a separate operational prerequisite. These results establish
the controlled Phase 2 foundation, not authorization to enable live collection or a background
scheduler.
