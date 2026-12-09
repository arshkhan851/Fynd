# Setup

## PostgreSQL (Windows, PowerShell)
From the repository root, create `.env` from the example if you do not already have one. This preserves any existing local settings:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Review the `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD` values in `.env` and set local development values if needed. The example values are for local development only.

Start PostgreSQL:

```powershell
docker compose up -d
```

Check the service and wait for `healthy` in the `STATUS` column:

```powershell
docker compose ps
```

Run the readiness check inside the container:

```powershell
docker compose exec db sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

Stop PostgreSQL while preserving its data:

```powershell
docker compose stop
```

Restart the stopped database:

```powershell
docker compose start
```

The database port is available only on `127.0.0.1:5432`; data persists in the named `fynd_postgres_data` volume. The root `.env` file is ignored by Git.

## API (Windows, PowerShell)
1. cd apps\api
2. py -3.11 -m venv .venv
3. .\.venv\Scripts\python -m pip install -r requirements.txt
4. Run database migrations from the API directory through the guarded runner: .\.venv\Scripts\python -m app.migration_runner upgrade head
5. Run: .\.venv\Scripts\python -m uvicorn app.main:app --reload
6. Open http://localhost:8000/health or http://localhost:8000/health/db
7. Test: .\.venv\Scripts\python -m pytest

### Competition listing API
`GET /competitions` returns competitions with a non-null canonical title, ordered by discovery time newest first and ID descending as a tie-breaker. It does not substitute pending evidence titles. The optional `q` parameter is trimmed and performs case-insensitive partial matching against canonical `title` and `description` columns only; empty and whitespace-only values behave like no search. The optional `category` parameter filters by an exact category slug. These filters can be combined. Candidate evidence is never searched. Pagination uses `limit` (default `20`, minimum `1`, maximum `100`) and `offset` (default `0`, minimum `0`). The response contains `items`, `total`, `limit`, and `offset`; `total` counts all matching competitions before pagination. Each item contains `id`, `title`, `format`, `official_url`, `event_starts_on`, `event_starts_at`, `registration_deadline_on`, and `registration_deadline_at`.

`GET /categories` returns categories ordered by name (case-insensitive), with the numeric `id`, `name`, `slug`, and `competition_count`. Counts include only competitions with a canonical non-null title, and categories with no eligible competitions are returned with a count of `0`.

`GET /competitions/{id}` returns `id`, `title`, `description`, `eligibility_summary`, `format`, official and registration URLs, registration/event dates, and `event_timezone`. Its public relationships are `categories` (`name`, `slug`, `is_primary`), `organizers` (`name`, `role`, `website_url`), `prizes` (`award_name`, `place`, decimal `amount` as a string, `currency`, `details`), and `sources` (`source_kind`, `source_url`, `publisher_name`, `publisher_homepage_url`). It returns `404` for missing competitions or records without a canonical title. Candidate, rejected, and superseded evidence is never returned or used as a fallback. External URLs are limited to credential-free HTTP(S) links. Source check status and verification timestamps are not exposed.

The web app requests the first page with `limit=20` from `API_BASE_URL`. Set `API_BASE_URL` in `apps\web\.env.local` to the API base URL; the local development value is:

```dotenv
API_BASE_URL=http://localhost:8000
```

### Kaggle adapter setup and authorization
The Kaggle adapter can be installed and its credentials configured as preparation: use `apps\api\.venv\Scripts\kaggle.exe auth login` from the repository root or `.\.venv\Scripts\kaggle.exe auth login` from `apps\api`; alternatively configure `KAGGLE_API_TOKEN` (never commit credentials). Adapter setup and credentials do not authorize discovery execution.

The current entry in `docs/sources/registry.toml` marks Kaggle as `auditing` with `fetch = "unknown"`. The `--kaggle` CLI execution is therefore refused by registry authorization before Kaggle authentication or requests. It will remain unavailable until the registry's reviewed authorization state explicitly permits fetching. Tests use mocked clients and do not contact Kaggle.

### Offline extraction evaluation
Run the deterministic fixture replay from `apps\api`:

```powershell
.\.venv\Scripts\python.exe -m app.discovery.evaluation
```

The benchmark reuses the Task 6A validator and fixed JSON fixture outputs. It does not fetch sources, call Ollama, authorize sources, or persist candidates. `expected_fields` in each fixture is the complete labeled set of supported facts for that sample. Field precision is correctly present field names divided by field names in accepted outputs; rejected outputs contribute no predictions. Field recall is correctly present field names divided by all expected field names; fields from rejected outputs count as misses. Exact-match accuracy is exact expected field/value pairs divided by all expected pairs; missing and rejected fields count as incorrect. Evidence grounding is exact, case-sensitive quote matches divided by evidence members in JSON-parseable outputs; malformed JSON has no quote denominator. Read precision alongside the separately reported validation acceptance/rejection counts because rejection can reduce the precision denominator. This small fixture corpus is a regression benchmark, not a production accuracy estimate; a matching quote does not establish semantic entailment.

### Manual evidence review
Discovery stores extracted values as candidate evidence; canonical competition fields and category assignments change only after authorized review. Seed the canonical category list idempotently, list pending evidence, or inspect a competition and its sources with the read-only CLI:

```powershell
.\.venv\Scripts\python.exe -m app.category_seed
.\.venv\Scripts\python.exe -m app.review.cli list --limit 100
.\.venv\Scripts\python.exe -m app.review.cli list --field category --limit 100
.\.venv\Scripts\python.exe -m app.review.cli show 123
```

The review CLI is read-only. Authenticated administrators can list and inspect evidence through `GET /api/v1/admin/evidence` and `GET /api/v1/admin/evidence/{evidence_id}`, and accept or reject a candidate through `POST /api/v1/admin/evidence/{evidence_id}/accept` or `/reject`. These endpoints use the active administrator's session identity; reviewer IDs are not supplied in request data. Category proposal creation and category unassignment are not available through this API. Category, topic, prize, and registration-status proposals are not inferred or created automatically.

Acceptance remains supported for `title`, `description`, `eligibility_summary`, `format`, `event_timezone`, `official_url`, `registration_url`, `registration_opens`, `registration_deadline`, `event_starts`, and `event_ends`. Date evidence must provide either an ISO date in an `on` value or an offset-aware ISO datetime in an `at` value. Format, timezone, and URL evidence is validated before applying it. Organizer, topic, prize, and registration-status evidence can be inspected or rejected, but cannot be accepted until their canonical mapping is implemented. The CLI does not merge competitions.

The API loads the root `.env` file without overriding environment variables already set by the process. `DATABASE_URL` is the preferred connection setting; leave it blank to have the API safely build a PostgreSQL URL from `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`, and `POSTGRES_DB`. A direct URL override must use URL-encoded credentials if they contain reserved characters.

## Known issues
- Plain `python` is 3.14 on this machine. Always use `py -3.11` for the venv.
