# FYND Coordination Baseline Evidence (Checkpoint 2)

Date: 2026-12-30  
Status: **PASS** (all five guarded PostgreSQL suites passed sequentially with zero skips and verified disposable cleanup)

## Baseline identity

- **Repository HEAD:** `b41d749a7141f66dd12df57a54cad2e44b8b1934` (`docs: add duplicate detection v1 specification`)
- **Coordination commit verified in history:** `8797cf7` (`feat: enforce transaction-scoped coordination for competition writers`)
- **Migration revision (current single Alembic head):** `c2f47a91d650` (`down_revision = b730e45f8c31`)
- **Runner SHA-256 (`apps/api/app/persistence_verification.py`):** `4f3e622adcc07f610738abd27186bbb957a179d7af9228908dd5eee97d5c97f0`
- **Database image:** `postgres:17.6` (`tmpfs: /var/lib/postgresql/data`, `--pull never`)
- **Docker context:** `desktop-linux` (`npipe:////./pipe/dockerDesktopLinuxEngine`)
- **Ambient `PG*` / `DATABASE_URL` / `DOCKER_HOST` environment keys:** none
- **Uncommitted changes active during run:**
  - `apps/api/app/persistence_verification.py` (Checkpoint 1: line 673 uses `ALLOWED_TEST_MODULES`)
  - `apps/api/tests/test_persistence_verification.py` (Checkpoint 1: sanitized outcome tests)
  - `apps/api/tests/test_pipeline_postgres.py` (Checkpoint 2 fix: dynamic single-head + `b730e45f8c31` ancestry check via Alembic `ScriptDirectory`)
  - `docs/DUPLICATE_DETECTION_V1.md` (pre-existing uncommitted specification revision)

## Executed commands (working directory: `E:\projects\Fynd\apps\api`)

1. `.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite coordination`
2. `.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite persistence`
3. `.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite review`
4. `.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite changes`
5. `.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite pipeline`

Prior to the full five-suite run, the updated `pipeline` suite was also verified standalone via the guarded runner:
- `project=fynd-persistence-69472f58dad743b0b01cc53171893957` — `9 passed`, exit `0`, removed cleanly.

## Five-suite baseline results

| # | Suite | Test module(s) | Passed | Failed | Skipped / xfailed / xpassed | Exit code | Stages | Disposable project removed |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `coordination` | `tests/test_competition_coordination_postgres.py` | 25 | 0 | 0 | `0` | `prepare`, `create`, `start`, `verify_runtime`, `migrate`, `tests` PASS | `fynd-persistence-f08f7f54091942e482a5792896d9663b` |
| 2 | `persistence` | `tests/test_discovery_persistence.py` | 33 | 0 | 0 | `0` | `prepare`, `create`, `start`, `verify_runtime`, `migrate`, `tests` PASS | `fynd-persistence-ea57732b717947daa8fa3e89a7f71dbb` |
| 3 | `review` | `tests/test_review.py` (31), `tests/test_review_service_stage3.py` (14), `tests/test_submission_approval.py` (27) | 72 | 0 | 0 | `0` | `prepare`, `create`, `start`, `verify_runtime`, `migrate`, `tests` PASS | `fynd-persistence-2a562e18b3d348c083db80bd68d746b3` |
| 4 | `changes` | `tests/test_competition_change_concurrency.py` | 3 | 0 | 0 | `0` | `prepare`, `create`, `start`, `verify_runtime`, `migrate`, `tests` PASS | `fynd-persistence-71de597cf154466baa5ae8ae8dbeffed` |
| 5 | `pipeline` | `tests/test_pipeline_postgres.py` | 9 | 0 | 0 | `0` | `prepare`, `create`, `start`, `verify_runtime`, `migrate`, `tests` PASS | `fynd-persistence-8b00913537d141d383648f3c280c7269` |
| **Total** | **5 suites** | **7 modules** | **142** | **0** | **0** | **all `0`** | **all PASS** | **all removed** |

`persistence_verification.py:test_module()` enforces that any `skipped`, `xfailed`, or `xpassed` result fails the suite.

### Recorded disposable resource IDs (removed)

- `coordination`: container `5ef7fff13d9e0307698389e2a4f9ae347213a5773d9935b9f5276713db25e43d`, network `273df0b0dbf6b302cb9a06c9931939553021d90afbedfb5f7da24ed309f08baf`
- `persistence`: container `85cd0fa70799c08b8408c57801bcd208feedae6bda79220422b3deb0eb436904`, network `9815bae9a05ec6e9f5376d50315aeb749c694786ceb78d3f3806e12905976b5b`
- `review`: container `2175f22e8baf00ed506e749d1766e799c0e7707a73e5aadb2ef277fc7e21bba2`, network `eb1018f317714d5d487b6f1a1cbb11a9a826b263a9db846623e62826ee2ff47e`
- `changes`: container `ceaba29471845ba1d81e04f1e3ae03970ddbf4c6c1e37dc7483d47c990566dee`, network `928767656fd3469d6d9b94f26426eade2bb6c3ecaf8e5d755c15ddb2405e3621`
- `pipeline`: container `51a920986701cd881e0051339b9ca8fb379d7f033e76fef13fc814fab4535a84`, network `fd48663aa8f62681dfc95fb980955d38d7890cd2b0b166f6f983691fdc60f014`

### Step 1 standalone `pipeline` run IDs (removed)

- `pipeline`: container `49a1da35afe8fb6597a03ad2895a47fd0edd004e3912a96e882258b082e61b49`, network `e312a10c8653a4c9c9d40a761a0d4835782fc696c828e5d01225adf90715a392`

## Post-run cleanup verification

- `docker ps -aq --filter "label=fynd.persistence-verification"` → empty (0 leftover containers)
- `docker network ls -q --filter "label=fynd.persistence-verification"` → empty (0 leftover networks)
- `docker volume ls -q --filter "name=fynd-persistence-"` → empty (0 leftover verification volumes)
- Pre-existing development volume (`fynd_fynd_postgres_data`) was not touched or mounted.

## Supporting checks

- **Ruff (`tests/test_pipeline_postgres.py`):** `All checks passed!` (exit `0`)
- **`git diff --check`:** exit `0`
- **Standalone unguarded `pytest -v -p no:cacheprovider tests/test_pipeline_postgres.py`:** failed closed during collection as expected (`exit 2`, `RuntimeError: Integration tests require FYND_TEST_PG_HOST_PORT as a decimal port from 1 to 65535` from `guard_isolated_postgres_integration_tests()`).
- **Known out-of-scope stale offline assertions (not modified in this checkpoint):**
  - `apps/api/tests/test_competition_change_foundation.py:415` (`get_heads() == ["b730e45f8c31"]`)
  - `apps/api/tests/test_pipeline.py:358` (`get_heads() == ["b730e45f8c31"]`)

## Notes

- This document contains sanitized verification metadata only; no credentials, connection strings, environment values, or raw container output are included.
- This baseline confirms Checkpoint 2 against commit `b41d749a7141f66dd12df57a54cad2e44b8b1934` and migration `c2f47a91d650` with the minimal uncommitted fixes noted above.
