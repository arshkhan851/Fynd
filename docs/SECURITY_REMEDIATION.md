# Phase 3E dependency security remediation

Verified on 12 December 2026 against `main` at
`4f66e3a2b80960397e7a4e304395c1c884fd67ad`. Changes remain uncommitted.
This assessment covers the frontend npm dependency graph and the existing lifecycle
regressions; it is not a comprehensive penetration test or a Python dependency audit.

## Baseline and changes

The fresh baseline `npm audit --json` exited 1: **9 affected package entries,
1 critical and 8 moderate**. These are package counts, not distinct advisory counts.
Cross-spawn also had two high-severity advisories, aggregated under its critical
package severity. Six moderate entries were propagated TypeScript ESLint dependencies.
React and React DOM had no reported advisories.

| Package/path | Before | After | Scope |
| --- | --- | --- | --- |
| Direct `next` | 16.4.3 | 16.4.5 | Production framework |
| Direct `eslint-config-next` | 16.4.3 | 16.4.5 | Development configuration; matching Next plugin |
| `eslint > cross-spawn` | 7.0.6 | 7.1.2 | Development tooling, Windows command execution |
| `eslint-config-next > typescript-eslint` and its coordinated packages | 8.72.1 | 8.75.0 | Development lint tooling |
| `typescript-eslint > @typescript-eslint/typescript-estree > minimatch` | 10.2.6 | 11.0.12 | Development glob matching |
| Direct `react` / `react-dom` | 19.3.0 | 19.3.0 | Unchanged |

Commands used in `apps/web`:

```powershell
npm install --save-exact next@16.4.5 eslint-config-next@16.4.5
npm update cross-spawn typescript-eslint
```

No overrides, forced audit fixes, extra direct dependencies or framework major
upgrades were introduced. The upstream TypeScript ESLint update selects minimatch
11; this is an upstream-supported transitive major change, not a forced override.
Its Node requirement is now `20 || >=22`; verification used Node 24.15.0 and npm
12.2.1. Next requires Node >=20.9.0. Its React/React DOM peer range includes
`^19.0.0`, covering the unchanged 19.3.0 versions.

Lockfile review also found expected aligned Next env/SWC/plugin updates,
TypeScript ESLint family updates, ignore 7.0.14 -> 7.0.17, brace-expansion
5.0.12 -> 5.1.4, semver 7.8.5 -> 7.8.6, and the minimatch dependency
`@isaacs/nonrecursive-glob-match` 1.1.0. Existing minimatch 3.1.5 copies under
other ESLint dependencies are outside these advisories' affected ranges.

## Advisory evidence and exposure

Links below are the GitHub-reviewed advisories checked during remediation.
Ranges shown apply to the installed major lines; some advisories also cover older
major versions. All listed findings are resolved in the resulting lockfile.

| Advisory | Severity | Affected range on installed line | Minimum fix | Fynd exposure assessment |
| --- | --- | --- | --- | --- |
| [GHSA-ghv9-86vm-4v8m](https://github.com/advisories/GHSA-ghv9-86vm-4v8m) | Critical | cross-spawn >=7.0.0 <7.1.0 | 7.1.0 | Windows batch command injection; developer/CI tooling path, not a discovered public API path. |
| [GHSA-m6qr-m48x-3xhh](https://github.com/advisories/GHSA-m6qr-m48x-3xhh) | High | cross-spawn >=7.0.4 <7.1.0 | 7.1.0 | Windows argument injection; same development dependency path. |
| [GHSA-w3gc-668g-rf8f](https://github.com/advisories/GHSA-w3gc-668g-rf8f) | High | cross-spawn >=7.0.0 <7.1.1 | 7.1.1 | Windows command-name/path injection; no exploit attempted. |
| [GHSA-g3hv-75wg-m249](https://github.com/advisories/GHSA-g3hv-75wg-m249) | Moderate | minimatch >=7.0.0 <11.0.1 | 11.0.1 | Glob amplification DoS in lint tooling; no application glob endpoint identified. |
| [GHSA-c859-jr93-m5j4](https://github.com/advisories/GHSA-c859-jr93-m5j4) | Moderate | minimatch >=7.4.0 <=11.0.7 | 11.0.8 | Literal escaping mismatch; development tooling, not registry authorization. |
| [GHSA-mfr8-8qww-v76h](https://github.com/advisories/GHSA-mfr8-8qww-v76h) | Moderate | Next >=16.3.0 <=16.4.4 | 16.4.5 | Root-param cache disclosure; no application `unstable_cache`/`use cache` combination found. |
| [GHSA-vc7v-qv4w-wrv8](https://github.com/advisories/GHSA-vc7v-qv4w-wrv8) | Moderate | Next >=16.2.0 <=16.4.4 | 16.4.5 | Nested cache metadata disclosure; no explicit nested application `use cache` found. |
| [GHSA-7qx7-33qx-rqx2](https://github.com/advisories/GHSA-7qx7-33qx-rqx2) | Moderate | Next >=16.0.0 <=16.4.4 | 16.4.5 | Image optimizer SVG rejection bypass; framework present, exploitability not dynamically tested. |
| [GHSA-f3mh-rxg3-f5g2](https://github.com/advisories/GHSA-f3mh-rxg3-f5g2) | Moderate | Next >=16.0.0 <=16.4.4 | 16.4.5 | Edge HttpOnly exposure; no Edge runtime route declaration found in application source. |
| [GHSA-pc58-hwjq-p385](https://github.com/advisories/GHSA-pc58-hwjq-p385) | Moderate | Next >=16.0.0 <=16.4.4 | 16.4.5 | Forwarded-response injection/disclosure; reviewed public loaders parse JSON instead of forwarding fetched Response objects. |
| [GHSA-rhh4-g77r-r9qj](https://github.com/advisories/GHSA-rhh4-g77r-r9qj) | Moderate | Next >=16.0.0 <=16.4.4 | 16.4.5 | Binary cache argument poisoning/disclosure; no explicit application `use cache` found. |
| [GHSA-vvgp-ww4w-46vf](https://github.com/advisories/GHSA-vvgp-ww4w-46vf) | Moderate | Next >=16.4.0 <=16.4.4 | 16.4.5 | Cache Components enabled in `next.config.ts`; relevant production configuration, patched without disabling caching controls. |

Absence of a source-level use is not proof of framework-level unreachability.
Patching was preferred over relying on exposure assumptions.

## Regression and reproducibility evidence

All results below were newly executed after upgrading, not inherited from Phase 3D.

| Command / working directory | Exit | Result |
| --- | --- | --- |
| `npm audit --json` / apps/web | 0 | Empty vulnerabilities object; info/low/moderate/high/critical/total all 0 |
| `npm ls next react react-dom cross-spawn minimatch typescript-eslint` / apps/web | 0 | Expected patched versions, React/React DOM deduplicated |
| `npm ls --all --json` / apps/web | 0 | No invalid dependency tree |
| `npm run lint` / apps/web | 0 | Passed |
| `npx tsc --noEmit --incremental false` / apps/web | 0 | Passed |
| `npm test -- --reporter=dot` / apps/web | 0 | 85 tests, 13 files; Vitest includes `src/**/*.test.{ts,tsx}` |
| `.\apps\api\.venv\Scripts\python.exe -B apps/api/tests/run_lifecycle_e2e.py` / repository root | 0 | Guarded migrations, 264 backend tests, production build, 7 browser tests and verified cleanup |
| `npm ci` / fresh temporary directory containing only copies of package.json and package-lock.json | 0 | 388 packages installed, zero audit findings; lockfile SHA-256 unchanged |
| `npm ls --all --json` / same temporary directory | 0 | Clean-install dependency tree valid |
| `git diff --check` / repository | 0 | No whitespace errors; only Git line-ending notices |

Clean-install directory: `%TEMP%/fynd-security-ci-8410c1944c994b2f8ef98da8a87a962f`.
It was retained outside the repository; existing node_modules and user files were
not removed. This verifies Windows installation reproducibility, not every target OS.

The harness executed these exact backend test modules with the API venv's
`python -B -m pytest -q`:

```text
tests/test_competition_change_concurrency.py
tests/test_competition_change_foundation.py
tests/test_review_date_precision.py
tests/test_review_router.py
tests/test_review.py
tests/test_review_service_stage3.py
tests/test_submission_approval.py
tests/test_competitions.py
tests/test_saved_opportunities_api.py
```

Result: **264 passed, 1 existing Starlette/httpx deprecation warning** in 8.24s.
The three real PostgreSQL concurrency/rollback tests are included in this count.
No development or production database was used.

The harness ran `node node_modules/next/dist/bin/next build` (exit 0 on the
first attempt) and `node node_modules/@playwright/test/cli.js test` (exit 0,
**7 passed** in 16.9s). Browser checks covered owner authentication/correction,
admin comparison/approval, rejection, real stale-revision 409, public search and
category updates, saved cancellation/removal/restoration, unauthorized/expired
session access, and mobile layout. Production server/client compilation passed.
No security-warning suppression or build retry was needed.

Disposable project `fynd-e2e-ca4d30a2502142e68fc51366594538ac` used
`postgres:17.6`, database `fynd_test`, dedicated user `fynd_test_user`, loopback
binding `127.0.0.1:49935`, and container
`44c5489eb4ed9c24735205ef5e47e76704c6cef1b525807275ce638b79222a96`.
The harness verified live data-directory tmpfs, no persistent mounts, exact
project/service identity and guarded migration identity. Migration head was
`e4f72a9c610b`. Exact-project teardown exited 0; subsequent project-filtered
container, network and volume queries were empty. Spawned API/frontend servers
were terminated by the harness.

## Focused security review and residual risks

- Backend session cookies remain Secure, HttpOnly and SameSite=Lax. The existing
  active-user, expiry/revocation and administrator checks in `auth/dependencies.py`
  remain unchanged. Browser authorization tests passed; local tests do not certify
  production TLS, reverse-proxy or cross-origin cookie deployment.
- Lifecycle routes retain authenticated owner/admin dependencies, bounded request
  bodies, strict versioned schemas and revision checks. No security control was
  weakened to accommodate the upgrade.
- No `dangerouslySetInnerHTML` use was found in frontend source. Reviewed public
  loaders validate parsed API data and use `cache: "no-store"`; authenticated
  lifecycle calls use credentials and no-store. These checks are not a complete XSS audit.
- `API_BASE_URL` is intentionally passed to browser components and must be a
  public endpoint with no embedded credentials. `NEXT_PUBLIC_APP_NAME` is public.
  Production API/CORS/TLS configuration still needs deployment-specific validation.
  The harness disables dotenv loading for Python and Next; no local secret file
  was read for this verification.
- No newly added package declared an install lifecycle script in the lockfile.
  Existing script-bearing entries are optional fsevents (macOS) and unrs-resolver.
  npm blocked unrs-resolver 1.12.2's postinstall under its allowScripts policy;
  no script permission was added. Its script delegates native preparation to
  napi-postinstall. Do not blanket-approve scripts in CI. Lint/build/tests passed
  under the observed installation policy.
- npm warns ESLint 9.39.5 is unsupported. It is development-only and has no current
  audit finding, but a separately reviewed supported-major tooling upgrade is
  warranted. No major ESLint migration was forced into this security patch.
- Existing non-failing warnings remain: Vitest's future native config-loader
  compatibility notice, Starlette/httpx deprecation, and Playwright color-variable
  notice. None was suppressed.
- Zero npm findings is a time-specific advisory result, not proof of no unknown
  vulnerabilities, Python-package safety, supply-chain integrity, or deployment
  hardening. No production deployment or exhaustive exploit test was performed.

**Recommendation:** accept the Phase 3E dependency-remediation milestone and clear
the previously reported npm advisory blocker. The tested lifecycle release candidate
passes regression verification. Production rollout remains subject to normal
deployment configuration review and owner approval; do not interpret this report
as an unconditional whole-system security certification.

Only `apps/web/package.json`, `apps/web/package-lock.json` and this report belong
to this task. Pre-existing Kaggle/discovery work and untracked directories were
preserved. No staging, commit or push was performed.
