# FYND duplicate detection and generation v1

Specification revision: 2026-12-30. Repository inspected on `main` at
`b41d749a7141f66dd12df57a54cad2e44b8b1934`.

This document is a design, not an implementation or a record of passing tests.
This revises the specification introduced in that commit. `docs/DISCOVERY_REVIEW.md`
documents the existing evidence-review interface, not this generation/classification
contract. All new fields, constraints, helpers and policy activation below are
proposals. None is implemented by this document.

## 1. Decisions, scope, and repository baseline

**Approved product definition:** a duplicate represents the same specific
competition occurrence or edition. Related series, different years, regions,
tracks, and editions are not automatically equivalent. A candidate means only
that a human comparison is warranted.

**Approved workflow:** generate a candidate; assess evidence and contradictions;
prioritize review; explicitly classify; separately consolidate; optionally
reverse. No score or classification automatically redirects, publishes, deletes,
or combines records. No second reviewer is required.

**Verified existing implementation:**

| Area | Source evidence | Implication |
| --- | --- | --- |
| Durable ordered pair | `apps/api/app/models.py:858`, `DuplicateCandidate` | Composite primary key; ascending pair; pending/same/distinct/deferred states; JSONB signals; algorithm version; Numeric(4,3) score constrained to 0..1. |
| Decision history | `models.py:893`, `DuplicateDecisionEvent` | Reasons, actor, expected/resulting revisions and reversal reference exist. There is no classification assessment snapshot or pair review version. |
| Current same decision | `apps/api/app/review/duplicates.py:251`, `decide()` | `confirmed_same` currently performs consolidation. It is not a classification-only operation. |
| Current reversal | `review/duplicates.py:349`, `reverse()` | Audited reversal checks revisions/dependencies. It does not reset the candidate to distinct. |
| Revision and redirect guards | `apps/api/app/competition_mutations.py:370`, `canonical_write_pair()` | Locks competition rows, checks revisions, restricts redirect mutation, rejects redirected targets and sources with incoming redirects. Both revisions increment. |
| Public visibility | `apps/api/app/competition_visibility.py:8` | Redirected competitions are excluded from public visibility. Redirecting changes availability without changing publication state. |
| Source refresh | `apps/api/app/discovery/persistence.py:86`, `_candidate_evidence_specs()`; `:123`, `_refresh_existing_source()` | Structured evidence is appended; excerpt-only changes do not duplicate evidence; observation freshness is distinct from reachability. No production duplicate matcher is implemented here. |
| Coordination | `apps/api/app/competition_coordination.py:26`, `:277`, `:302` | Exclusive transaction gate, physical-root checks, supported external transaction handle, early enrollment and fatal-state handling exist. No pre-commit authorization-expiry hook exists today. |

Everything below marked **proposed** requires implementation and verification.
Approved product rules do not establish that current code already implements them.

## 2. Candidate eligibility and deterministic priority

**Proposed generation rules implementing the approved decisions:** exclude
self-pairs and records already redirected. Retain old pairs involving redirected
records for historical review; never silently substitute endpoints.

At least one of these connections must exist:

1. Exact occurrence-specific external ID in the same authorized registry namespace.
2. Exact normalized event-specific official URL.
3. High title similarity plus a matching organizer.
4. High title similarity plus compatible complete event intervals.

Contradictions do not remove an otherwise eligible pair. A reused strong anchor
with conflicting years, editions or dates is especially important to review.
Organizer-only, registration-portal-only, recurring-title-only and deadline-only
matches never qualify. Saved, Pipeline and private notes are never matching inputs.

An adapter/registry policy must establish that an external ID identifies an
occurrence, not a series. A URL must identify an event, not a homepage, generic
registration service or recurring-series landing page. Do not infer this merely
from a plausible path or a publisher name. Unsupported scope is unknown and
cannot activate a strong-anchor rule. These scope policies are proposed; the
existing fields do not themselves prove occurrence specificity.

Retain the earlier title threshold: set-token Jaccard similarity >= 0.92 emits
`title_similarity`; lower values emit no such signal. Section 3 defines the exact
normalization and integer comparison. Empty token sets do not match. The threshold
is a provisional retrieval heuristic, not calibrated confidence.

Organizer corroboration requires the same public `Organizer.id` through authorized
`CompetitionOrganizer` associations. Equal names on different IDs are display
context only and never satisfy `organizer_match` in v1. `SourcePublisher` is not an
organizer. Private organizer contact details are excluded.

| Approved band | Proposed deterministic evaluation |
| --- | --- |
| Critical | Strong occurrence ID or event-specific URL plus a material edition/date contradiction. |
| High | Strong occurrence ID or event-specific URL without that contradiction. |
| Medium | No strong anchor; eligible title-plus-organizer or title-plus-event-interval connection; no established edition/year/region/track distinction. Date conflicts remain visible. |
| Low | No strong anchor; eligible title-plus-organizer or title-plus-event-interval connection; at least one established edition/year/region/track distinction. This is related-event review context, not a new admission rule. |

Evaluate mutually exclusive branches: strong anchor with an edition/date conflict
is Critical; strong anchor without either is High; otherwise an eligible pair with
an established occurrence distinction is Low; all other eligible pairs are Medium.
An unknown distinction is not an established conflict. Section 3 specifies exactly
how distinctions are established. Low is not an extra admission route for title-only
or organizer-only records. No priority branch changes candidate eligibility.

**Mathematical reachability of `Low` in v1:** for two titles that differ by one
year or edition token (`U = I + 2`), the eligibility condition `100 * I >= 92 * U`
simplifies to `8 * I >= 184`, or **`I >= 23` shared unique tokens** (at least 24
unique tokens in each title). Ordinary short hackathon titles differing by a year
or edition token therefore do not pass `0.92` and are excluded by eligibility,
not routed to `Low`. In v1, `Low` primarily captures differing policy-declared
`region`/`track` values on distinct occurrence IDs or official URLs, plus
ultra-long titles (at least 23 shared unique tokens) differing by year or edition.
Whether to relax `0.92` for related-event discovery is a deferred product
decision and is not changed in this v1 specification.

Within each band use original candidate `created_at`, then ascending pair IDs.
Do not bump creation time on repeated detection. No additive bonuses or penalties
are needed for v1. Contradictions are explicit review context, not hidden negative
weights. If the existing numeric `score` is retained, **proposed ordinal encoding**
is Critical 0.900, High 0.700, Medium 0.500, Low 0.300. These fit its existing
constraint and are not probabilities. API/UI expose bands, not percentages.
Legacy scores must not be silently interpreted as these bands. The proposed
algorithm identifier is `fynd-duplicate-v1.0.0`; it is not an existing production
contract. Signal schema version is `1`, assessment schema version is `1`, and
impact schema version is `1`. Any normalization, policy interpretation, priority or
witness-rule change requires a new algorithm identifier and compatibility review.

## 3. Evidence, provenance and contradiction rules

**Verified mappings:** `review/service.py:94-119` and
`discovery/persistence.py:86-120` use the following persisted names. Scalar
evidence uses `field_key=""`.

| Canonical Competition column | FieldEvidence.field_name | observed_value |
| --- | --- | --- |
| `title` | `title` | `{"title": "..."}`; discovery may additionally store `source_external_id`. |
| `official_url` | `official_url` | `{"official_url": "..."}` |
| `registration_url` | `registration_url` | `{"registration_url": "..."}` |
| `event_starts_on` / `event_starts_at` | `event_starts` | `{"on": "YYYY-MM-DD"}` / `{"at": "ISO timestamp with offset"}` |
| `event_ends_on` / `event_ends_at` | `event_ends` | Same date/timestamp structure. |
| `registration_deadline_on` / `registration_deadline_at` | `registration_deadline` | Same date/timestamp structure. |

External ID is metadata on title evidence, not a canonical Competition column.
Never invent an `external_id` evidence field, `event_start` field, or organizer
relationship from a publisher. Organizer links are actual canonical associations;
do not assume arbitrary organizer evidence JSON has already been selected into them.

**Proposed resolution:**

- Verify evidence belongs to the evaluated competition and its source belongs to
  that same competition. The composite source/evidence FK helps enforce this
  (`models.py:697`), but application validation must still check current identity.
- Registry evidence requires current registry identity, source URL authorization,
  `store` and `internal_review` permission and the field's current permission.
  External ID comparison additionally requires the source namespace to equal the
  compared registry namespace and title permission to cover its stored metadata.
- Prefer selected evidence to candidate observations. Never use rejected or
  superseded evidence as current support; retain it as historical context.
  Selected evidence is not automatically truthful or still authorized.
- If current authorization denies selected evidence, do not substitute an agreeing
  canonical value to bypass that denial. Mark the field unusable for matching and
  flag dependent classifications for review. Do not disclose denied raw values.
- For authorized non-registry submission evidence, validate its linked submission,
  approval and permitted use through the existing approval path. For manual or
  legacy evidence lacking a verifiable structured authorization link, do not infer
  authorization from an excerpt. Use the canonical value only where independently
  attributable to an authorized canonical write and no denied selected evidence
  controls that field. Otherwise mark authorization unresolved and require review.
- Canonical comparisons without supporting evidence must explicitly say canonical,
  record competition ID/revision/column, and use null source/evidence IDs. Never
  fabricate provenance. Candidate evidence cannot override contradictory selected
  or canonical values by choosing the most favorable observation.
- Evaluate all authorized active material observations for conflict. A selected
  value and conflicting canonical value produce an integrity/conflict warning,
  not an arbitrary winner. Multiple authoritative values must remain visible.

### Exact matching and authorization contract

The following is normative for the proposed algorithm. Implementations must agree
on normalized values, eligible pairs, witnesses, bands and canonical JSON bytes for
identical input, policy versions and evaluation time.

- **Text:** use Unicode Character Database 14.0.0. Apply NFKC, default full case
  folding, then NFKC again. Reject invalid Unicode, NUL and control characters
  other than ordinary text whitespace. Tokens are maximal contiguous sequences
  of Unicode category L, M or N characters; all other characters separate tokens.
  Deduplicate and sort tokens by Unicode scalar value. Do not stem, translate,
  remove stop words, strip digits or transliterate. No runtime Unicode-version
  substitution is allowed without a version change. The inspected
  `apps/api/.venv` Python 3.11.0 runtime currently provides
  `unicodedata.unidata_version == "14.0.0"`, which is not a guarantee across
  future runtimes; implementations must assert that exact version at startup or
  matching entry and fail closed if it differs. Because NFKC folds compatibility
  characters, test suites must explicitly cover superscript/subscript digits
  (e.g. `²` → `2`, `₂` → `2`), Turkish dotted `İ` (`U+0130` → `i` + `U+0307`,
  staying one token via categories `L`+`M`), and German sharp `ß` (`Straße` →
  `strasse`), documenting whether normalized collisions are expected behavior.
- **Title comparison:** let I and U be token-set intersection and union counts.
  Emit `title_similarity` only if U > 0 and `100 * I >= 92 * U`. Store integer
  `intersection_count` and `union_count`, not platform-dependent floating point.
  Preserve the original title separately for authorized review.
- **Occurrence distinctions:** preserve every title token. A year distinction is
  established when each evaluated title has exactly one distinct four-ASCII-digit
  token from 1900 through 2199 and those years differ. An edition distinction is
  established when each normalized title has exactly one unambiguous number
  immediately before or after the token `edition`; recognize ASCII decimal numbers
  with optional `st`, `nd`, `rd`, `th` suffix and compare their integer values.
  A suffix must agree with English ordinal rules (11..13 endings use `th`, otherwise
  final digit 1/2/3 uses st/nd/rd and all others th); signs/fractions are unsupported.
  Multiple alternatives, malformed ordinals or missing tokens are unknown, not
  conflicting. No heuristic region or track extraction is allowed. Region/track
  conflict may come only from an adapter-policy-declared exact capture in a
  persisted occurrence ID or official URL, retaining that field's provenance.
  Capture values compare by the text normalization above without token reordering.
  No new canonical edition, year, region or track columns are assumed.
- **Dates:** use the interval rules below. Every endpoint must have valid provenance.
  Invalid/incomplete or mixed-precision intervals are indeterminate. Date conflict
  requires complete, same-precision disjoint intervals. It does not establish an
  edition conflict by itself. Timestamp input is RFC3339 with explicit Z or
  +/-HH:MM offset, at most six fractional digits and no leap seconds; naive dates
  are not promoted to timestamps. Validate the raw string with an anchored
  RFC3339 regex (requiring the `T` separator, valid calendar/clock ranges,
  rejecting `:60` leap seconds, and enforcing 0..6 fractional digits and explicit
  offset) **before** calling Python `datetime.fromisoformat()`, because bare
  `fromisoformat()` accepts non-RFC3339 variants (such as space separators or
  naive inputs). UTC formatting is fixed to microseconds with Z. No local
  timezone or IANA-version inference is used to compare these instants.
- **Organizer:** compare shared Organizer primary keys, not publisher identity or
  name similarity. Retain association competition/organizer IDs and public name
  as canonical provenance, with null evidence/source IDs when none exists. Source
  authority or canonical-write audit must establish permitted use; missing support
  is unknown. No private profile/contact fields enter this decision. See the
  canonical attribution rules below: `competition_changes/service.py:88-103`
  `snapshot()` does not record `organizers`, so unlinked manual organizer
  associations cannot claim audit attribution in v1.
- **External IDs:** compare the complete nonempty stored `source_external_id` string
  exactly, case-sensitively, within the same registry namespace. Do not trim, coerce
  numbers or extract an ID from a URL. Require a validated title evidence row and
  matching CompetitionSource registry identity. A versioned scope policy must
  explicitly declare that namespace occurrence-specific and define an anchored
  accepted ID grammar. Missing policy, nonmatching values or a series-level ID
  cannot support the strong anchor.
- **URL keys:** for supported public HTTPS URLs reuse the existing
  `normalize_source_url()` semantics: lowercase/trailing-dot-normalize host, omit
  port 443, retain path (empty becomes `/`), remove fragment and only the existing
  tracking keys, retain order/encoding of other query segments. Do not sort query
  keys, decode path escapes, fold path case or merge trailing slashes. Reject
  credentials, unsafe/secret-bearing URL shapes and unsupported schemes/ports.
  An explicit official-target policy supplies the allowed **exact** hosts and anchored
  event-path/query grammar; registry fetch-host permission is a separate check.
  **Exact-host requirement:** existing `discovery/urls.py:13-18`
  `_host_allowed()` accepts subdomains (`host.endswith(f".{allowed}")`), which
  must **not** be inherited for official-target matching. Official-target URL
  matching must reuse only the URL parsing, scheme/port/credential rejection,
  lowercase/trailing-dot host normalization, path preservation, and tracking-key
  stripping semantics of `normalize_source_url()` (`discovery/urls.py:48-60`),
  paired with an explicit **exact-host equality** check (`host == allowed`).
  Generic portals, homepage/series paths and session/token query parameters are
  excluded by policy. No network fetch or fuzzy URL equality is performed.
- **Policy form:** a reviewed manifest, separate from the current strict registry
  schema, contains registry namespace, exact official-target hosts, occurrence-ID
  templates, URL path-segment templates, allowed ordered query-key templates,
  excluded generic paths, capture definitions and a policy version. Templates
  consist only of literal text and named captures accepting either 1..128 ASCII
  letters/digits/underscore/hyphen, or 1..10 ASCII digits; literal separators must
  disambiguate adjacent captures. There is no regex, wildcard host, recursive rule,
  optional segment or executable policy code. URL path segments are not decoded;
  query keys/values must match the prescribed ordered template. At most 64 rules,
  32 segments and 8 captures per rule; input ID <= 512 UTF-8 bytes and URL <= 2048.
  Match the whole input; reject ambiguous multiple rule matches. Captures label
  occurrence ID/year/edition/region/track only where the reviewed source contract
  establishes that meaning. No source is enabled by default. Activation follows
  the durable authorization
  protocol in section 4. The actual host/adapter policies still require separate
  reviewed data; this document does not invent production source approvals.
- **Authorization resolution:** validate evidence/source/competition identity first;
  then current scope, `store`, `internal_review`, field use and grant restrictions
  through the existing registry authorization functions; then the durable policy
  epochs in section 4. Pass an explicit UTC evaluation date/time consistently.
  Unknown, expired, malformed or denied authority produces no positive witness.
  Submission evidence additionally requires the actual structured approved-submission
  link and its current permission path. Manual canonical use follows the strict
  attribution rules below; a human-readable excerpt is insufficient. If that
  attribution is ambiguous, exclude the field. A denied selected value blocks
  canonical fallback even when a historical write was authorized. All paths use
  the shared resolver.

**Field authorization is separate from operation authorization:**
`authorize_source_operation()` has no field argument. For every contributing
item, validate the evaluated competition, source ownership, evidence/source identity,
registry namespace, authorized source URL, and exact `field_name` membership in
current `use.fields`. Both operation permissions and applicable grant coverage must
pass. Title permission also governs its external-ID metadata. Operation permission
alone never authorizes arbitrary stored evidence.

**Canonical attribution rules (H2):** existing `competition_changes/service.py:88-103`
`snapshot()` captures `FIELDS`, `categories`, and `publication_state`, and does
**not** include `organizers`. `CompetitionChangeEvent` (`models.py:1077-1114`)
records `before_values` and `after_values` without a changed-columns list, and
`discovery_lifecycle.apply()` creates admin events without source authorization
links. Therefore, v1 applies four distinct rules and never invents missing
provenance:

| Basis | Required authority / attribution check | Unresolved result |
| --- | --- | --- |
| Registry-sourced field | Validated `CompetitionSource` + `FieldEvidence` + current registry authorization (`store`, `internal_review`, field grant, URL/scope policy) + active policy epoch. | Denied/unknown; blocks canonical fallback for that field. |
| Submission-linked organizer | Approved `OrganizerSubmission` link (`approved_competition_id`) + matching `CompetitionOrganizer` row + permitted submission use. **Gap note:** `CompetitionOrganizer` (`models.py:508-521`) stores only `(competition_id, organizer_id, role)` with no submission/source FK; on multi-organizer competitions, unattributed links cannot be distinguished from manual rows and require either a human policy decision or a future provenance FK. | `unknown`; never emits positive `organizer_match`. |
| Manual / canonical scalar or date field | Applied `CompetitionChangeEvent` for this competition where `before_values[col] != after_values[col]`, `after_values[col]` equals the current canonical value, and no denied selected evidence controls that field. Record `competition_id`, `competition_revision`, column, and audit event ID with null source/evidence IDs. | `unknown`; excluded from matching. |
| Manually linked `CompetitionOrganizer` without submission/evidence authority | No existing change-event snapshot proves organizer provenance. | **Must** resolve to `unknown`; never emits positive `organizer_match`. |

Extending `snapshot()` or adding provenance columns to `CompetitionOrganizer` is
optional future work outside v1 and is not assumed to exist.
- **Complete-set assessment:** inspect all relevant active observations, including
  conflicting selected/candidate values; use rejected/superseded rows only for history
  and invalidation. A favorable witness cannot suppress unfavorable authorized
  evidence. An unresolved mandatory field or incomplete enumeration marks the
  assessment incomplete and prevents classification/consolidation; safe eligible
  detection context may still be recorded with that warning.

For positive field comparisons, use the highest available authorized provenance
rank. If that rank has multiple distinct normalized values, retain all as conflict
context; do not select a lower-rank value to manufacture a clean comparison. A
positive witness may establish eligibility alongside a conflict, but the entire
conflict set must be assessed and shown before a human decision. Absence of optional
data is a complete assessment with a missing value, not an incomplete enumeration.
Known contradictory evidence is also assessable; an inaccessible required basis,
malformed input or truncated enumeration is incomplete. This distinction prevents
"incomplete" from becoming an automatic rejection of all contradictory candidates.

The existing registry has no occurrence-scope manifest or durable authorization
epoch, and manual sources lack a direct change-request FK. These are explicit
implementation dependencies. Unknown provenance must reduce coverage, not invent
permission. No Saved/Pipeline data can remedy missing evidence.

Official/registration target URL comparison and registry source-host permission
are different questions. Reuse existing conservative URL normalization where
applicable; do not change HTTP to HTTPS, strip edition-bearing paths/query values,
or fetch targets during matching. Unsupported URL shapes produce no exact signal.

**Date semantics:** date-only intervals are inclusive calendar-date intervals;
timestamp intervals are inclusive instants normalized to UTC. Complete intervals
overlap when max(start) <= min(end). Mixed precision is indeterminate. Missing
endpoints, invalid order and unsupported timezone data do not create an overlap
signal or a definite disjointness claim. A deadline is not an event interval.
Disjoint dates are a review conflict, not conclusive proof of different editions:
an event may have been rescheduled. Explicit edition/year/region/track differences
must cite their source values and remain distinct unless a human resolves them.

### Bounded detection context

**Proposed:** use a versioned JSON envelope containing the ordered pair, priority,
signals and contradiction indicators. Documented signal types are
`external_id_exact`, `official_url_exact`, `title_similarity`, `organizer_match`,
`event_interval_overlap`, `registration_url_exact`, `deadline_exact`,
`edition_conflict`, `event_interval_conflict`, and `authoritative_value_conflict`.
Registration/deadline signals explain context only; they do not add rank or
independently admit pairs. Every signal carries its algorithm version, field
names, compared normalized values, competition IDs and real provenance IDs where
available. Interval witnesses separately identify `event_starts` and `event_ends`
and each endpoint's precision/provenance.

Retain exactly one deterministic witness per signal type. Endpoint provenance ranks
are selected evidence = 0, authorized canonical attribution = 1, candidate evidence
= 2. Order endpoints by ascending competition ID. For each endpoint sort by
`(rank, competition_id, source_key, evidence_key, field_name, field_key, value_bytes)`;
`source_key` and `evidence_key` are `(0, numeric_id)` when present and `(1, 0)` when
null. Composite interval endpoint provenance is ordered starts then ends. A paired
witness key is the ordered endpoint keys, then canonical compared-value bytes.
Select the lexicographically smallest witness per type. Contradiction witnesses
follow the same rule after considering the complete conflicting-value set. Signal
types sort by their exact ASCII names. Never use recency or random iteration order.
Conflict detection examines the full eligible set before choosing a display
witness. A single witness is not the complete detection history or the complete
classification assessment. Show other current authorized evidence in review.

The exact envelope keys are `schema_version`, `algorithm_version`, `pair`,
`priority`, `assessment_complete`, `incomplete_reasons`, `signals`. `pair` is two
ascending integer IDs. Each signal has exactly `type`, `algorithm_version`,
`field_names`, `left`, `right`, `comparison`, `explanation_code`. Each endpoint has
`competition_id`, `provenance_kind`, `source_id`, `evidence_id`, `field_name`,
`field_key`, `value`; intervals use a value object with `precision`, `start`, `end`
and an ordered `endpoints` provenance array in `comparison`. Canonical provenance
includes `competition_revision` in `comparison`. Explanations are fixed codes
mapped to versioned human-readable templates; no arbitrary source prose becomes
a diagnostic label. Additional signal-specific comparison keys are integer title
counts, registry namespace/policy-rule ID for external ID, official policy-rule ID
for URLs, shared organizer ID, interval precision, or distinction kind. Reject
unknown keys/types rather than guessing their meaning.

`field_names` and `incomplete_reasons` are sorted unique ASCII strings;
`provenance_kind` is exactly `selected`, `canonical` or `candidate`.
`explanation_code` equals the signal type and resolves to a fixed template for that
algorithm. For ordinary positive comparisons left/right identify the ordered pair;
an `authoritative_value_conflict` may compare two observations of one endpoint,
ordered by their provenance keys, without inventing evidence for the other endpoint.

| Signal type | Endpoint normalized value | Required signal-specific comparison data |
| --- | --- | --- |
| external_id_exact | Exact external ID string, with `field_name=title` | registry_namespace, policy_rule_id |
| official_url_exact | Normalized official URL string | policy_rule_id |
| title_similarity | Sorted title token array | intersection_count, union_count |
| organizer_match | Shared numeric Organizer ID | organizer_id |
| event_interval_overlap / event_interval_conflict | Object with precision (`date` or `timestamp`), start, end | precision and the two endpoints' starts/ends provenance arrays |
| registration_url_exact | Normalized registration URL string | Empty signal-specific object; safe authorized URL only, not an eligibility rule |
| deadline_exact | Object with precision and normalized deadline | precision; mixed precision never emits equality |
| edition_conflict | Object with kind (`year`, `edition`, `region`, `track`) and normalized value | distinction_kind; policy_rule_id only for policy captures |
| authoritative_value_conflict | Complete normalized scalar/date value of the same field | conflict_field; conflicting observations must both have valid provenance |

In addition, comparison carries ordered canonical endpoint revision references when
canonical provenance is used. No other optional comparison data is admitted. Dates
and intervals use the actual `registration_deadline`, `event_starts`, `event_ends`
field names. Original structured values remain in durable assessment snapshots;
normalization does not overwrite them. A missing selected external-ID attribute is
not an ID observation: resolve that metadata among authorized rows containing it,
without bypassing a denied title-field permission.

Canonical JSON uses UTF-8 without BOM, Unicode-scalar-sorted object keys, no
insignificant whitespace, integers in shortest decimal form, lowercase JSON
booleans/null, and no floats/NaN/infinity. Strings escape quote and backslash, use
the short JSON escapes for backspace/form-feed/newline/carriage-return/tab, and
lowercase `\u00xx` for other U+0000..U+001F characters; all other valid Unicode
characters remain literal. Do not escape slash or substitute ASCII-only encoding.
Dates use `YYYY-MM-DD`; aware timestamps use UTC `YYYY-MM-DDTHH:MM:SS.ffffffZ`.
Decimal metadata, if needed in a historical snapshot, uses `{"decimal":"value"}`
with no exponent/leading plus, no redundant leading or fractional trailing zeroes and zero as
`0`; it never influences priority. Arrays have the explicit ordering defined here, and
sets are sorted before serialization. Measure bounds on these serialized UTF-8 bytes.

Serialize deterministically with a maximum 16 KiB detection envelope. Do not
truncate identifiers or necessary conflict provenance to fit. Oversized context
must yield a fixed, observable candidate-local failure and roll back the candidate
savepoint; do not silently present a partial assessment as complete. Durable human
assessment snapshots are a separate proposed field and must not be squeezed into
this detection bound. Assessment snapshots and impact assessments each have a
1 MiB bound. Enumerate by stable primary key, with maximum 10,000 relevant evidence
rows and 1,000 affected competitions/pairs per assessment. Detect an extra row
beyond a bound and mark incomplete; never evaluate only a favorable prefix. Above
these bounds, reject classification/consolidation with a fixed incomplete-assessment
reason. These are proposed conservative operational limits, not measured capacity
claims. Raising them requires versioned review and load evidence.

For an existing pending pair, recompute the full current authorized witness set and
replace its detection envelope and ordinal score atomically with the deterministic
result. Do not union old and new witnesses or retain a withdrawn favorable witness.
If the pair no longer qualifies, retain its historical envelope/score and durable
pair, but expose it as currently ineligible on recomputed assessment, outside the
currently eligible pending queue. The historical priority is not a current rank.
It cannot authorize a decision based on obsolete signals. Do not delete or fabricate
a new priority. An unchanged eligible envelope causes
no write. Preserve original `created_at`. Do not silently migrate a pending row
from another algorithm version; flag it for an explicitly reviewed re-evaluation
operation. No separate detection-history guarantee is made. Generation cannot alter
any reviewed pair's score, signals, timestamps,
review state or decision history. A stale reviewed pair is resurfaced through its
derived validity status, not silently reopened by generation.

## 4. Classification validity and exact stale-state explanation

### Durable invalidation: option comparison and recommendation

**Existing support:** Competition has a general `revision`; evidence and duplicate
reviews have audit events; discovery refresh can append evidence without a
Competition revision increment. Registry policies are loaded from files, not a
database policy-history table. These facts do not provide a complete material-change
boundary today.

| Option | Assessment |
| --- | --- |
| Replay all existing audit events after classification | Avoids a new Competition counter but is insufficient: discovery observations and file-policy changes do not share a complete ordered audit stream. Repairing the gaps requires a new event stream plus replay semantics. |
| Current snapshot equality plus general Competition revision | Insufficient: change-and-revert can restore equal values; general revisions include irrelevant changes and miss evidence-only and authorization changes. |
| Per-Competition monotonic assessment version plus durable per-authority/field authorization epochs | Recommended. Requires a migration and participating-writer integration, but equality of explicit monotonic dependencies is simple to validate and does not require complete history replay. |

**Proposed:** add `Competition.assessment_revision`, nonnegative bigint starting at
0 for existing rows. Each successful material mutation increments it under the
coordination gate and Competition row lock, in the same savepoint as the mutation.
Never reset, decrement or reuse a value. Overflow fails closed. A rollback also
rolls back the increment. Multiple committed logical transitions, including A -> B
-> A in one outer transaction, increment at each transition; no net-value shortcut.
Only the supported material-write helper may perform these increments.

The fixed material basis is title, description, eligibility_summary, format,
official_url, registration_url, registration_opens, registration_deadline,
event_starts, event_ends, event_timezone, public organizer identities/names, source
identity/ownership, and redirect topology. Their on/at date columns are included.
Description/eligibility/format are conservatively material because they may encode
edition/region/track facts; v1 does not attempt semantic change classification.
Any new distinct structured observation for these fields, changed selected evidence
identity, or review-state change/removal of relevant evidence increments the version.
The source/evidence identity and all values used in its authority resolution are
included. Canonical and evidence writers, source reassignment/deletion paths and
shared Organizer-name changes must participate; the latter increments every linked
competition's assessment version in ascending ID order. Unsupported writers cannot
be enabled with this guarantee.

Category/topic/prize assignments, cosmetic excerpts, confidence, observation/check
timestamps and ordinary update timestamps are not identity inputs in v1 and do not
increment this version by themselves. Exact repeated structured observations do
not increment it. Human reasons may reference context, but excluded fields cannot
become hidden decision dependencies; expanding the material basis requires a new
assessment version contract. Deadline/registration URL changes are conservatively
material even if they did not generate the candidate. This replaces the earlier
ambiguous "if relied upon" rule.

This adds explicit lifecycle metadata writes to source refresh; existing canonical
values and general revision semantics remain unchanged. Future refresh regression
tests must distinguish the new assessment counter from canonical content. It is
not already implemented by the current source-refresh code.

**Integration with canonical-write protections (H4):** existing
`competition_mutations.py` enforces strict field allowlisting that currently
blocks direct mutation of a new counter:

- `_pending_canonical()` (`competition_mutations.py:42-57`) flags every
  `Competition` column attribute as canonical, flags every column update on an
  existing `CompetitionSource` (including `last_observed_at`, lines 61–65) as
  canonical, and flags only `selected`-related transitions on `FieldEvidence`
  (lines 66–76).
- `canonical_write()` (`competition_mutations.py:354-364`) approves only the
  declared fields plus `revision`.
- `canonical_write_pair()` (`competition_mutations.py:497-520`) rejects any
  changed `Competition` column other than `duplicate_of_id` and `revision`.
- `_refresh_existing_source()` (`discovery/persistence.py:123`) does not enter
  `canonical_write()` at all and sets `source.last_observed_at = func.now()`
  (`:153`). A Session-class `before_flush` listener is installed by
  `competition_mutations.py`; `_refuse_unresolved_flush()` returns early outside
  active canonical/initial/pair contexts when the Session is not marked blocked.
  Refresh therefore does not depend on the listener being absent. Preserve that
  protection and its rejected-transaction state when integrating material counters.
- `reject_evidence()` (`review/service.py:751-779`) updates
  `evidence.review_state = "rejected"` directly (`:770`) without entering
  `canonical_write()` or incrementing `assessment_revision`.

Implementation must add an internal-only assessment-mutation helper guarded by a
`ContextVar` token (mirroring `_initial_insert`) and explicitly update:

1. `_pending_canonical()` to: (a) route `assessment_revision` changes through the
   internal-token check rather than treating them as unguarded canonical edits;
   and (b) exempt `CompetitionSource.last_observed_at`-only updates (when no
   other `CompetitionSource` column changed and the row is not deleted) so
   observation-timestamp refreshes never trigger `CanonicalMutationError` when
   flush protection is active.
2. `canonical_write()`, `canonical_write_pair()`, and `write_canonical_fields()`
   to permit exactly one `+1` increment via the internal helper inside the same
   savepoint when a material field or redirect changes, while continuing to reject
   any direct caller edit to `assessment_revision` with `CanonicalMutationError`.
3. `_refresh_existing_source()` to invoke the internal helper (under the already
   enrolled coordination gate and row lock) **only** when a genuinely new distinct
   structured observation for a material field is inserted — never on exact
   repeats, cosmetic excerpts, or `last_observed_at`-only updates.
4. `reject_evidence()` (`review/service.py:751-779`) and every other evidence
   review-state transition/removal writer (including candidate evidence creation,
   selection, superseding, rejection, and deletion for material fields) to
   invoke the internal helper inside the same savepoint/transaction so
   `assessment_revision` increments once per material transition.

### Durable authorization and time boundaries

**Proposed new table:** `DuplicateAuthorizationEpoch`, keyed by
`(authority_kind, authority_id, field_name)`, with nonnegative `revision`, validated
non-secret active policy basis/digest and nullable `valid_until` in UTC. Authority
kinds are registry, approved_submission and canonical_change; IDs refer to actual
registry identity, submission identity or applied canonical-change audit identity.
This is a typed application mapping, not an invented existing polymorphic FK.
Validate identity against its real source; unknown/missing mapping fails closed.
The basis covers store/internal_review decisions, field grants, source scope and
matching-policy interpretation, not credentials. Epoch rows are never deleted or
reset and denied states are retained.

**Sentinel rows and dependency vector (M2):** to prevent source-wide or
registry-wide revocation-and-restoration from requiring mass fan-out across every
field row, `DuplicateAuthorizationEpoch` uses two reserved sentinel `field_name`
values alongside exact material field names:

- `"__source__"`: tracks source-wide basis changes for `authority_kind = "registry"`
  only (`status`, `operations.store`, `operations.internal_review`,
  `terms_decision`, `grant.status`, `grant.expires_on`, and
  `audit.next_audit_due`) for one `("registry", <registry_source_id>, "__source__")`.
  For `authority_kind = "approved_submission"`, `"__source__"` tracks only
  submission approval/revocation/permission-status changes on
  `("approved_submission", <submission_id>, "__source__")`. `canonical_change`
  events are immutable applied audits and do **not** use `"__source__"` sentinels.
- `"__registry__"`: tracks registry-wide basis changes (`contact_url_checked_on`
  and the active matching-policy manifest version) under one canonical key
  format: `("registry", "global", "__registry__")`. Do **not** alternate between
  `"global"`, `"registry"`, and manifest IDs as `authority_id`; store the active
  manifest identifier inside the row's non-secret policy basis/digest column.
- Exact material `field_name` values (e.g., `title`, `official_url`,
  `event_starts`): track field-scoped grants and field permissions.

Every classification snapshot records **all** applicable sentinel rows plus all
relevant material field epoch rows in its dependency vector. A source-wide or
registry-wide revoke-and-restore increments the corresponding sentinel row and
permanently invalidates every dependent classification without fanning out across
field-specific rows. Unrelated sources, registries, or fields remain unaffected.

Activate every policy/permission transition through a coordinated transaction that
updates this basis and increments its epoch, including revocation then restoration
to the identical old policy. Unrelated field/authority changes do not change a
classification's dependency vector. Add new relevant authority dependencies only
through a material source/evidence mutation, which changes assessment_revision.
Existing permission evaluators remain authoritative for the decision; the epoch is
a durable change marker, not a grant that can override a current denial.

File policy updates must be validated and activated through this protocol before
becoming effective for duplicate operations. Compare the loaded approved manifest
identity with the activated database basis. Unactivated or mismatching policy
fails closed. Do not claim that polling a file digest detects a revoke-and-restore
that happened between polls. Such unmanaged changes are unsupported and must stop
duplicate writes until reconciled by explicit activation. This is a required
operational/writer integration, not an existing registry feature.

**One validated policy basis:** capture one UTC evaluation instant and load the
whole registry once with that explicit date. Resolve all relevant source operations
and fields against that same validated registry and immutable matching manifest,
not independently reloaded files per evidence item. Reuse the existing
`authorization_decision()` rules for each operation after full loader validation;
calling the decision helper alone is not a substitute for loader grant checks.
Record a non-secret digest of the complete validated policy dependencies and compare
it with the activated epoch basis inside the operation's database transaction.
A missing or mismatched basis blocks assessment/actions. Revalidation at mutation
and pre-commit boundaries must verify current activated versions, time boundaries,
and the loaded-policy identity; an epoch is never a replacement for authorization.

**Whole-registry failure semantics:** `load_registry()` validates all records and
approved sources, not just the requested source. An unrelated invalid entry can
therefore make authorization temporarily unavailable. Fail closed without exposing
restricted values or manufacturing a durable revocation event for otherwise
unchanged authorities. This availability failure differs from dependency-specific,
monotonic classification invalidation. Do not weaken the loader to target-only
validation. Existing environment-key, audit-note, and adapter checks still apply;
no credential values belong in policy digests, snapshots, or diagnostics.

**Exact UTC expiry boundaries (M1):** inspected `apps/api/app/discovery/registry.py`
applies three distinct date comparisons and defaults `today = today or date.today()`
(host local date, **not** UTC) in **two** places: `authorization_decision()`
at line **1385** and `_load_registry()` at line **1613**. Duplicate evaluation
must therefore capture one explicit UTC `eval_time: datetime` per operation and
always pass `today=eval_time.date()` to `load_registry()` and
`authorize_source_operation()`.

**Trigger semantics and `grant.expires_on` coverage:** duplicate assessment
calls `authorize_source_operation(source_id, "store", ..., today=eval_time.date(), trigger=None)`
and `authorize_source_operation(source_id, "internal_review", ..., today=eval_time.date(), trigger=None)`
(matching `discovery/persistence.py:168-174`; duplicate assessment never runs a
`fetch` trigger). In `authorization_decision()` (`registry.py:1453-1461`),
`grant.expires_on` is checked when `terms == "permission_required" or trigger == "scheduled"`,
**and** in `_load_registry()` (`registry.py:617-623`) `grant.expires_on < today`
is **always** enforced whenever `grant.status == "granted"` regardless of
`terms_decision` or `trigger`. Therefore, whenever `grant.status == "granted"`,
`grant.expires_on + 1 day` at `00:00:00Z` **always** bounds `valid_until`.

The classification's `valid_until` is `min(...)` across every applicable boundary:

| Registry field | Existing check | Inclusive/exclusive semantics | Exact UTC invalidation boundary (`valid_until`) |
| --- | --- | --- | --- |
| `audit.next_audit_due` | `registry.py:1449-1450` (`due <= today`) | Exclusive | `next_audit_due` at `00:00:00Z` |
| `grant.expires_on` | `registry.py:617-623` (when `grant.status == "granted"`) and `:1458-1461` (`expiry < today`) | Inclusive | `expires_on + 1 day` at `00:00:00Z` |
| `registry.contact_url_checked_on` | `registry.py:1511-1512` (`checked < today - timedelta(days=90)`) | 90-day inclusive window | `contact_url_checked_on + 91 days` at `00:00:00Z` |

At classification record the exact authority/field epoch vector and that computed
`valid_until`. Once `eval_time >= valid_until`, the old classification is
permanently unusable, even if the grant or audit is later renewed. Renewal
activates a new epoch before use; never extend a historical snapshot's
`valid_until`. A read-only GET can report expiry without writing an epoch. Mutation
paths materialize pending time-based authorization transitions under the gate before
evaluating/activating a renewal.

**Proposed pre-commit expiry hook (H1):** existing `CoordinatedTransaction.commit()`
(`competition_coordination.py:173-190`) and `_before_commit()` (`:219-222`) verify
only physical root identity and `pg_locks` advisory-lock ownership. They do
**not** currently provide a pre-commit authorization-expiry hook. To enforce
time-bounded duplicate mutations on delayed caller-owned commits without
redesigning the gate, this specification proposes one minimal, opt-in
pre-commit precondition hook in `competition_coordination.py`:

- Register a callable bound strictly to the current physical root transaction
  (never global state and never replacing caller commit/rollback ownership).
- Run registered checks before `self.root.commit()` in
  `CoordinatedTransaction.commit()` and inside `_before_commit()` for
  session-owned roots.
- Store checks on the physical-root coordination handle. Clear them only when
  that physical root completes, through `_finish()` (including session-owned root
  completion). A joined Session's commit, rollback, close, or transaction-end event
  must not clear an externally owned root's checks. Savepoint rollback does not
  clear them either. Subsequent roots and pooled connections never inherit checks.
- On expiry or failure, poison the binding/handle and fail closed with a fixed
  `Failure` category (proposed: `AUTHORIZATION_EXPIRED` or `ROLLBACK_REQUIRED`)
  without silently rolling back caller-owned work.

This hook is **proposed, not currently implemented**, and requires focused
review and PostgreSQL verification before enabling time-bounded duplicate writes.

### Validity rule

A classification is usable only if it is the pair's latest explicit classification,
has not been superseded or invalidated by a reversal, its two assessment revisions
and every authorization epoch still match, its recorded time boundary has not
passed, and current complete assessment/authorization/topology checks succeed.
Any durable dependency mismatch is irreversible for that event: returning values
cannot restore the old monotonically increasing versions. A new human event records
the current vector. On reversal clear the current-classification pointer for use
as an authorization, preserve its event, and require fresh classification.

An active consolidation retains its original classification as the historical
authorization used for that action. Its own redirect/version changes do not undo
the consolidation or demand an immediate new classification; display "used by active
consolidation" separately from eligibility to authorize a new action. Subsequent
material changes can flag the active pair for inspection, but never automatically
reverse it. Ordinary classification of redirected endpoints remains prohibited.

Snapshots additionally retain the old values and provenance to explain why the
versions differ. Where a change-and-revert leaves equal current values, say that a
material version changed and show the applicable existing change/review audit
records when available; never falsely label equality as uninterrupted validity.
Every counter/epoch increment must atomically append a proposed
`DuplicateAssessmentChange` event: subject kind, actual subject identity, new
version, fixed reason, relevant before/after material values or non-secret permission
descriptors, provenance IDs, server timestamp, and real actor when present. Reference
existing approval/review events where available; do not alter those events. This
small append-only change log supplies explanation, not a second approval workflow.
It is not required for replay-based validity: the counters remain authoritative.
Source additions cite immutable evidence IDs; source removals preserve the material
before snapshot. Bound each change event to 1 MiB and reject an oversize mutation
rather than increment without an explainable event. Permission events retain the
revoked/restored sequence, so a file-policy revert cannot erase the explanation.

**Proposed durable assessment:** each new human classification event records a
schema-versioned snapshot of both competition revisions and assessment revisions,
the authorization epoch vector and valid_until, material canonical
values, public organizer links, relevant evidence IDs/full structured values and
review states, source identities, current authorization outcomes/policy identity,
redirect topology, and the assessed conflicts plus the human reason. Store the
normalized comparison basis as well as identifiers; a hash alone cannot explain
what changed. Do not snapshot private contacts, credentials, Saved or Pipeline.

On detail retrieval and again inside every mutation transaction, recompute the
current assessment and compare it with the latest explicit classification snapshot.
The general Competition revision is a request concurrency token, not the validity
version. Discovery can append evidence without changing that revision; its proposed
assessment_revision increment and current evidence enumeration cover that path.
Compare the normalized material projection, excluding general revision/update times
and other explicitly irrelevant metadata. Equality of that projection is necessary
for a consistent explanation, not sufficient
to override a changed durable version.

| Change | Required behavior |
| --- | --- |
| Identity-bearing title, occurrence ID, official URL, organizer identity, edition/region/track or event dates change | Stale; explicit reclassification. |
| New structured evidence adds a material alternative/contradiction, even if not selected | Stale; review old/new values and provenance. |
| Selected evidence changes, becomes superseded/rejected, disappears, or authorization is denied/unknown | Stale or unverifiable; block consolidation. Equivalent replacement still requires re-review of its basis. |
| Redirect/consolidation/reversal changes either endpoint or its relevant component | Stale; explicit topology-aware re-evaluation. |
| Deadline/registration URL, description/eligibility/format or registration-open facts change | Stale under the fixed conservative material basis, even if the values later revert. |
| Exact repeated observation, excerpt-only difference, `last_observed_at` advance | Not stale by itself. |
| Irrelevant canonical revision change, generic update timestamp | Fetch current revisions and renew explicit consolidation confirmation; do not relabel the historical decision. |

Do not allow a reviewer to omit mandatory material fields or add untracked hidden
dependencies through free text. If the fixed basis cannot support a reliable
decision, leave the pair unresolved rather than silently changing the algorithm.

Return old/new values, provenance IDs, classification event ID and fixed reason
codes such as `material_evidence_added`, `authorization_changed`,
`canonical_identity_changed`, `redirect_topology_changed`. Where authorization now
forbids disclosure, show a restricted-value marker plus safe provenance/reason,
not the denied old text. Failure to verify validity blocks consolidation.

Validity is derived from durable monotonic dependencies and current checks; the
original event remains immutable. A new classification
appends a new event and supersedes the old decision for current use, without
rewriting it. Detail and action APIs must compute this even if no background job
has marked the row stale. Queue discovery must also find stale reviewed pairs;
the current pending-only query is insufficient.

## 5. Human workflows and concurrency tokens

**Proposed classification:** require administrator authentication, explicit
same-occurrence/distinct-occurrences action, reason, expected competition revisions,
expected pair review version and the classification event the client saw (nullable
for first review). Also require the server-issued assessment digest shown to the
reviewer, covering material canonical state, current relevant evidence, policy
identity and topology. Recompute it inside the transaction: competition revisions
and pair versions alone do not detect new discovery evidence. The digest is a
concurrency token, not a replacement for the durable explainable snapshot.
Re-read material state under coordination and row locks. If a
reviewer saw an older assessment, return a conflict with refreshed safe context;
never automatically retry a human decision. Record conflict acknowledgement in the
reason/assessment. Classification changes only review metadata/history, not
Competition revisions, publication or redirects.

Reject ordinary classification while either endpoint is redirected or the pair has
an active consolidation. Offer the topology-aware re-evaluation or explicit reversal
workflow instead; do not permit a new distinct classification to leave an active
same-occurrence redirect silently in place.

**Proposed consolidation:** separate endpoint/button and confirmation. Require an
explicit survivor, source, reason, current expected competition revisions, pair
review version, exact latest classification event ID and the server-issued impact
token described below. Verify that classification
is same-occurrence, current, authorized and unreversed; verify redirect topology,
existing publication safety rules and allowed endpoints. Perform redirect, both
competition revision increments, active-consolidation metadata and event insertion
in one transaction. Never copy arbitrary fields from source to survivor. A distinct,
stale, historical-only or unverifiable classification cannot authorize this action.

Every new consolidation event must also contain an immutable schema-versioned
`redirect_transition` payload with exactly `source_id`, `survivor_id`,
`before_source_target`, `after_source_target`, `before_survivor_target`,
`after_survivor_target`. IDs are the two distinct members of the event's ordered
pair; before_source_target and both survivor targets are null; after_source_target
equals survivor_id. Record its nonnull authorizing classification reference and
the existing expected/resulting revisions. Do not infer historical direction from
current Competition rows. Reversal events retain the same source/survivor IDs,
before_source_target = survivor_id and after_source_target = null; survivor targets
remain null. Each cycle has its own consolidation UUID, direction and reversal.

### Consolidation impact token

The server constructs impact schema `1` for the explicit survivor choice. Include
algorithm version, ordered candidate pair, source/survivor, latest classification
ID, pair review version, full current assessment digest/dependency vector, both
Competition revisions, and the current redirect component touching either endpoint.
For each component member record ID, redirect target, general revision and assessment
revision. Empty and absent sets have explicit empty-array representations.
Include every overlapping candidate involving either endpoint or a component member:
ordered pair IDs, review version, current classification ID and validity, active
consolidation ID, and the action's explicit affected/unaffected classification list.
Include current publication-safety outcomes and one-hop/cycle/dependency checks.
Any further competition whose state must change must be explicitly enumerated;
v1 rejects rather than silently expands beyond its two-row redirect operation.
Saved/Pipeline counts, owners and notes are neither affected data nor token inputs.

Sort competitions by numeric ID, pairs lexicographically, and event references by
canonical lowercase UUID. Encode using section 3 canonical JSON. The token is
`dup-impact-v1:` followed by lowercase SHA-256 of those exact bytes, returned only
by the authenticated admin assessment endpoint. No separate persisted token column
is needed: durable versions and event references are its basis. Do not put a
timestamp or random nonce into the digest; return a separate earliest validity
deadline, which the server enforces.

The client echoes only the token and explicit action choices/version fields, never
an authoritative assessment payload. Under the gate, lock/reload state, recompute
the complete impact independently, and compare the supplied fixed-format token
with the newly computed token. Malformed/missing token or mismatch returns 409 with
safe refreshed impact; no write and no automatic retry. A new B-C classification,
new overlapping candidate, changed pair version or topology therefore requires
fresh confirmation even if A-B's Competition revisions are unchanged. This token
detects stale confirmation; it is not authentication, proof that a human read the
screen, or permission to skip any server-side validation. Preserve the confirmed
impact digest and affected pair/version list in the consolidation event payload.

### Reversal compatibility and independent overlaps

**Legacy events** (no new-format version/payload): retain the existing strict
revision-equals-original-result, actual redirect and dependency/overlapping-decision
checks. Do not fabricate missing survivor direction. If current rows and the single
unreversed legacy event cannot establish ownership unambiguously, block and report
that a separately reviewed legacy repair is required. An old revision mismatch is
not silently waived by this migration. Legacy reversal **does** require a
server-recomputed `dup-reversal-impact-v1:` token based on current topology and
overlapping pairs, in addition to those strict legacy revision checks. On success,
append a new-format `reversed` event (`event_schema_version = 1`,
`consolidation_event_id` referencing the legacy consolidation,
`classification_event_id = NULL`, `redirect_transition` describing the edge
inspected and cleared now, and `impact_snapshot` required), clear
`active_consolidation_event_id` (and `current_classification_event_id` if set),
set `review_state = 'reversed'`, and increment `review_revision` atomically.

**New-format events:** `DuplicateCandidate.review_revision` starts at `0`, and
every human action increments it **before** inserting the event, so all new-format
events have `pair_review_revision >= 1`. Use current expected Competition
revisions and pair review version, require the exact active consolidation UUID,
its immutable direction, no previous reversal of that UUID, and the current
source -> survivor redirect. Current revisions need not equal the historical
consolidation results. Lock and enumerate the affected topology and overlapping
pairs, validate one-hop invariants, and use an analogous `dup-reversal-impact-v1:`
server-recomputed token for explicit impact confirmation. Do not require that the
authorizing same classification is still valid to reverse: reversal is the safe
way to separate a potentially mistaken pair.

A valid independent D -> A does not itself block reversing B -> A. Clear only B's
redirect, leave D -> A and all private data unchanged, increment B/A assessment and
general revisions, and invalidate affected classifications through their monotonic
dependencies. If B has incoming redirects, A redirects elsewhere, the active UUID
does not own this edge, or the topology is inconsistent, reject; no flattening or
automatic repair. Independent pending or historical classifications are context,
not blanket blockers; their current versions are included in impact confirmation.

The existing `reverse()` revision checks and blanket overlapping-same query cannot
be reused unchanged for new-format events. Separate validated legacy/new paths.
Clear active_consolidation_event_id and current_classification_event_id on successful
new reversal, append its event and increment pair review_revision atomically. A new
cycle requires a fresh explicit classification after that reversal. An old reversal
request cannot target a later active UUID even if the selected survivor is identical.

**Proposed reversal:** require the exact active consolidation event, expected pair
review version and current competition revisions, reason and explicit confirmation.
Revalidate ownership of the current redirect and dependencies. Remove only that
redirect; increment affected competition revisions and append a reversal atomically.
Never erase events, transfer private data or infer a distinct classification.

After reversal display "Previously consolidated; reversed; re-review required".
The old same classification remains historical, not reusable authorization. A new
explicit classification followed by a new explicit consolidation is permitted
without a cooldown. Each consolidation has at most one reversal; historical cycles
remain separately identifiable. Replayed requests conflict rather than duplicating
events. No arbitrary second-reviewer restriction is introduced.

## 6. Transaction protocol

**Existing gate:** exclusive `pg_advisory_xact_lock(0x46594E44, 1)`, before domain
reads, row locks, writes or savepoints; <= 5-second acquisition timeout respecting
stricter caller limits; PostgreSQL READ COMMITTED; physical outer-root ownership.
`enroll_session()` handles a fresh Session. Existing roots require verified
enrollment. External roots use `begin_connection()` and its retained handle and
`handle.session()`, not arbitrary Connection commits. Savepoint rollback retains
the gate; outer completion releases it. Do not replace this with a Session flag.

**Proposed operation order:**

1. Enroll/verify the gate before participating reads. Repeated persistence calls
   reuse the same verified root; do not acquire an additional late anchor lock plan.
2. Read current endpoints, relevant redirect component and overlapping pairs after
   gate acquisition. Under READ COMMITTED these queries see prior gate-holder commits.
3. Lock affected Competition rows in ascending ID order; then candidate pairs in
   lexicographic order; then mutable dependent rows in a documented stable order.
   Immutable decision events are referenced and validated, not rewritten.
4. Revalidate expected revisions, pair review version, latest classification ID,
   assessment revisions, authorization epochs, current authorization, evidence,
   action impact token and topology. Do not rely on stale ORM identity
   map values. Check all related pairs needed for the transitive decision.
5. Mutate and append audit events; condition candidate updates on expected review
   version and increment it once per human action. Commit only if this layer owns
   the root; caller-owned roots remain caller-owned. Validate expiring authorization
   at the last supported pre-commit database check and record its evaluation time.
   This is the authorization linearization point; it is not a claim that wall-clock
   expiry cannot occur while a commit response is in transit. Gate ownership and
   rollback-required checks remain mandatory at commit.

For discovery, preserve existing URL advisory locking and candidate savepoints
inside the already enrolled outer root. Flush new source/evidence before matching;
on refresh match only when genuinely new structured evidence was appended. Pair
creation uses ascending IDs and PostgreSQL conflict handling. Update pending pairs
only under an explicit pending predicate/row lock; reviewed rows are unchanged.
Source/evidence, observation timestamp and candidate generation roll back together.

### Database and candidate failure taxonomy

Use structured exception types and driver SQLSTATE, never error-message matching.
Only recoverable candidate failures are counted and followed by another candidate.

| Failure | Required handling |
| --- | --- |
| `CoordinationError`, lost root/gate, connection invalidation, DBAPI disconnect, SQLSTATE class `08`, server shutdown `57P01`/`57P02`/`57P03` | Transaction-fatal. Poison coordinated enrollment, propagate and require owner rollback. |
| Deadlock `40P01`, serialization failure `40001`, other class `40` | Transaction-fatal even if a savepoint might technically recover. No automatic whole-transaction retry in v1. |
| Lock unavailable/timeout `55P03`, cancellation `57014`, failed transaction `25P02`, invalid transaction state class `25` | Transaction-fatal in this workflow; do not downgrade to a candidate failure. |
| Resource/system/internal errors classes `53`, `58`, `XX`; unknown SQLAlchemy/driver database errors | Transaction-fatal; fixed diagnostic category, no raw SQL/output. Fail closed on an unrecognized state. |
| Typed candidate validation, unsupported/oversize detection context, invalid candidate data detected before SQL | Candidate-local: rollback candidate savepoint, retain gate, increment failed once, continue. |
| `23514`, `23502`, `23503`, `23505` or class `22` | Local only if a reviewed allowlist identifies the specific constraint/data conversion as attributable to this candidate and rollback/session usability are confirmed. Otherwise fatal. Do not treat all IntegrityError as recoverable. |
| Expected duplicate pair conflict | Use PostgreSQL ON CONFLICT plus locked-state checks; not an error and never reset a reviewed row. |
| KeyboardInterrupt/SystemExit/other interruption | Propagate; never convert into candidate success or retry. Preserve caller ownership and require rollback of unfinished work. |

The existing discovery catch rethrows `CoordinationError` but broadly catches other
exceptions (`persistence.py:309-317`). In addition, `persist_candidates()`
(`persistence.py:168-174`) currently calls `authorize_source_operation()`
**before** acquiring the coordination gate (`:224-228`) and omits
`today=eval_time.date()` (defaulting to host local `date.today()`). Integration
must:

1. Capture one explicit UTC `eval_time` and pass `today=eval_time.date()` to
   every `authorize_source_operation()` call.
2. Revalidate `store` and `internal_review` authorization (and active policy
   epoch basis) **after** acquiring/verifying coordination enrollment and before
   any candidate read, savepoint, or write, eliminating the pre-gate TOCTOU
   window.
3. Classify raw DB exceptions at the `persistence.py:309-317` boundary and
   poison the enrollment before rethrowing fatal failures — never swallow fatal
   database errors (`08*`, `40P01`, `40001`, `55P03`, `57014`, `25P02`, `53*`,
   `58*`, `XX*`, or unknown driver errors) as candidate-local failures.
The multi-source executor must propagate the same fatal type, not continue another
source in a poisoned transaction. Candidate savepoint rollback failure is itself
fatal. When caller owns the transaction, do not commit/rollback it behind the caller;
supported commit paths must refuse it until rollback. Prior uncommitted successful
candidate counters are not durable successes after a fatal outer rollback: report
batch aborted, with committed results only after outer owner confirmation. No
implicit transaction restart or hidden retry is permitted.

The gate coordinates participating writers only. SQL constraints, versions and
state checks remain necessary. Raw SQL, unsupported external commits, unintegrated
writers and out-of-band registry policy replacement are not made safe by this gate.
Use the activated policy/epoch protocol in section 4 and one immutable validated
policy basis per operation. Database-backed activation participates in the gate;
an unmanaged file edit is not transactionally locked and must block duplicate
operations rather than count as a supported activation. This is not a claim of
global deadlock prevention or detection of unreported real-world permission changes.

## 7. Transitive relationships and cycles

For A-B classified same and consolidated B -> A, an earlier B-C classification
becomes stale because its endpoint topology changed. Preserve B-C and its events.
Show A as the current survivor and require explicit comparison of A-C. Do not
rename B-C, move its events, or infer A-C equality. An explicit re-evaluation can
create/find the ordered A-C pair and cite B-C as historical context; A-C receives
its own human classification and current evidence assessment.

Keep v1 redirects one hop: targets must not redirect; sources with incoming
redirects cannot be redirected. Thus consolidating A into C while B -> A exists
is rejected. Do not automatically flatten components. A new source D -> A can be
allowed after current component checks and an independent valid D-A classification;
it must not modify B's data. Self-redirects, cycles and inconsistent legacy chains
are rejected. Legacy anomalies require a separate repair plan, not opportunistic
changes during review.

Current `_has_overlapping_same_decision()` treats pending and confirmed-same
overlap as a blanket blocker (`review/duplicates.py:230`). **Proposed replacement:**
inspect current redirect topology and latest valid decisions for affected pairs.
Pending overlap alone is not identity proof or an unconditional veto. Show affected
classifications and their impending invalidation in consolidation confirmation.
Competing active redirects and unsupported component changes remain blockers.
The global gate plus ordered row/version checks prevents a participating generator
from inserting an unseen overlapping pair during this operation. New pairs after
commit must evaluate the new topology. Advisory locks alone do not enforce these rules.

## 8. Atomicity and dependent-record policy

**Proposed v1 policy:** consolidation is a reversible redirect, not physical data
merging. No competition is deleted. No dependent competition FK is repointed.

| Actual relationship | Existing constraint | Required preservation |
| --- | --- | --- |
| `CompetitionSource.competition_id` (`models.py:650`) | CASCADE on competition deletion | Keep original competition/source identity; never move sources. |
| `FieldEvidence(source_id, competition_id)` (`:697`) | Composite source FK, CASCADE | Preserve all evidence and review events. Repointing only one column is invalid. |
| `EvidenceReviewEvent.evidence_id` (`:779`) | RESTRICT | Preserve immutable evidence-review history. |
| `SavedCompetition` (`:169`) | PK(user, competition); CASCADE on delete | Keep bookmarks on original IDs, including users who saved both. No automatic deduplication or transfer. |
| `ParticipationRecord` (`:1118`) | Nullable competition FK SET NULL; unique active(user, competition) | Preserve each record's owner, status, note, revision and archive state. No transfer or collision resolution. |
| `ParticipationEvent` (`:1150` onward) | FK to record, CASCADE | Keep all private history; never use it as matching evidence. |
| Organizer/category/topic/prize links (`:508-619`) | Competition FKs CASCADE | Preserve each competition's associations and facts independently. |
| `OrganizerSubmission.approved_competition_id` (`:392`) | RESTRICT | Preserve approval identity; never redirect submission ownership. |
| Change requests/events (`:973`, `:1051`) | RESTRICT; composite request/competition FK | Preserve original approved-change and revision history. |
| Duplicate candidates/events (`:858`, `:893`) | RESTRICT competition/pair references | Keep ordered pair identity and historical decisions. |
| `Competition.duplicate_of_id` (`:104`) | Self-FK RESTRICT | Only authorized redirect creation/removal; never delete the target. |

Private list visibility remains owner-controlled. Existing public predicate excludes
redirected records; Saved can display unavailable details and Pipeline can retain a
null summary. Do not treat consolidation as permission to disclose an unpublished
survivor. An optional public survivor link must independently pass public visibility
and must not alter bookmark/Pipeline semantics. That UI enhancement is not a data
transfer and is not required to claim this v1 is safe.

All actual writes (redirects, Competition revisions, pair lifecycle metadata and
audit events) share one transaction. A failure at any write rolls all back. Since
dependent rows are deliberately unchanged, reversal has no private data merge to
undo. Future reassignment of private records requires a separate product contract.

## 9. Required schema changes and historical compatibility

**A migration is required for the approved workflow.** Existing JSON signals and
review_note are not a substitute for durable human assessment history.

**Proposed minimal extensions, subject to migration review:**

- Add `Competition.assessment_revision` with a nonnegative check and default 0.
  Existing records begin at 0; do not invent pre-migration material history.
  No old classification is declared valid merely because both counters are 0.
- Add `DuplicateAuthorizationEpoch` as specified in section 4: composite primary
  key `(authority_kind, authority_id, field_name)`, nonnegative bigint revision,
  non-secret validated active policy basis/digest and nullable UTC valid_until.
  Explicitly validate allowed authority kinds and field names. No current registry
  file schema or current table already provides this feature.
- Add append-only `DuplicateAssessmentChange` for explanation with four nullable
  subject columns: `competition_id` (FK `competitions.id`, `ON DELETE RESTRICT`),
  `authority_kind`, `authority_id`, and `field_name` (composite FK to
  `duplicate_authorization_epochs(authority_kind, authority_id, field_name)`,
  `ON DELETE RESTRICT`). Enforce a strict XOR `CHECK` constraint:
  `(competition_id IS NOT NULL AND authority_kind IS NULL AND authority_id IS NULL AND field_name IS NULL) OR (competition_id IS NULL AND authority_kind IS NOT NULL AND authority_id IS NOT NULL AND field_name IS NOT NULL)`.
  Add partial unique indexes on `(competition_id, new_version)` where
  `competition_id IS NOT NULL` and on
  `(authority_kind, authority_id, field_name, new_version)` where
  `authority_kind IS NOT NULL`. Require positive `new_version`, fixed reason
  category, bounded before/after JSONB, server timestamp and nullable real actor FK.
  Counter/epoch increment and event insertion are one transaction. Version is
  historical scalar data, not an FK to a mutable current-version value; only the
  durable subject identity is referenced. No generic timestamp-only boundary
  substitutes for these versions.
- Add `DuplicateCandidate.review_revision` (nonnegative bigint, default 0;
  incremented before inserting each human event so new-format events record
  `pair_review_revision >= 1`), `current_classification_event_id` and
  `active_consolidation_event_id` (nullable). These are explicit current pointers;
  event history remains append-only. Add a queue index
  `(review_state, score DESC, created_at ASC, competition_a_id ASC, competition_b_id ASC)`
  and a partial index on `active_consolidation_event_id` where
  `active_consolidation_event_id IS NOT NULL`.
- Add to decision events a nullable versioned `assessment_snapshot` JSONB,
  nullable `pair_review_revision`, and nullable `classification_event_id` identifying
  the exact decision authorizing a new consolidation. New classifications require
  snapshots and pair versions. Use same-pair composite foreign keys for event
  pointers/references, backed by appropriate composite uniqueness; forbid cross-pair
  references. Validate referenced event action inside the locked transaction.
- Add `event_schema_version` (legacy existing rows null; new inserts 1), validated
  `redirect_transition` JSONB for new consolidation/reversal events, and an
  `impact_snapshot` JSONB containing the canonical impact digest and affected
  pair/version list. Enforce JSON object shape, required keys, integral pair-member
  IDs, allowed nulls and the direction rules in section 5. Expected/resulting
  revisions remain the existing scalar columns, not duplicate conflicting values in
  JSON. Cross-check reversal direction with its referenced consolidation in the
  locked action handler (except for a new-format reversal of a legacy consolidation,
  whose direction records the edge inspected and cleared now). Record server
  evaluation time for time-bounded authorization decisions.
- Add distinct `classified_same` and `classified_distinct` event actions. Keep
  historical `confirmed_same`, `confirmed_distinct`, `consolidated`, `reversed`
  values and meanings. Do not rename historical same events as classification-only.
- **Explicit constraint replacements and retentions (M3):**
  - **Replace `ck_duplicate_candidates_review_state`** (`models.py:868`, keeping
    `String(24)` — `"classified_distinct"` is 19 characters) to allow
    `('pending', 'confirmed_same', 'confirmed_distinct', 'deferred', 'classified_same', 'classified_distinct', 'consolidated', 'reversed')`.
  - **Replace `ck_duplicate_decision_action`** (`models.py:897`,
    `a619d34e7b20_duplicate_decision_history.py:86`, keeping `String(24)`) to
    allow `('confirmed_same', 'confirmed_distinct', 'consolidated', 'reversed', 'classified_same', 'classified_distinct')`.
  - **Replace `ck_duplicate_decision_result_revisions`** (`models.py:908`,
    `a619d34e7b20_duplicate_decision_history.py:98`) with the action- and
    schema-version-aware matrix below.
  - **Replace `uq_duplicate_decision_pair_consolidated`** (`models.py:934-938`,
    `a619d34e7b20_duplicate_decision_history.py:123`), which currently allows
    only one historical same/consolidated event per pair. A pair may have several
    consolidation/reversal cycles. The locked candidate's single active pointer,
    pair-version compare-and-set and current redirect checks enforce one active cycle.
  - **Retain `uq_duplicate_decision_reversed_consolidation`**
    (`a619d34e7b20_duplicate_decision_history.py:130`) to prevent double reversal.
  - **Retain `ck_duplicate_decision_consolidation_reference`** (`models.py:918`,
    `a619d34e7b20_duplicate_decision_history.py:107`): reversal references its
    consolidation through the existing column; the new classification reference is
    separate.
  - **Add `CHECK (event_schema_version IS NOT NULL AND event_schema_version = 1) NOT VALID`**
    on `duplicate_decision_events`. The explicit `IS NOT NULL` clause is
    mandatory: in PostgreSQL three-valued SQL logic, `NULL = 1` evaluates to
    `UNKNOWN` and satisfies a bare `CHECK (event_schema_version = 1)`. With
    `IS NOT NULL`, PostgreSQL natively rejects new legacy-`NULL` inserts while
    leaving existing historical rows untouched and requiring no extra trigger.
- Make `(candidate_a_id, candidate_b_id, pair_review_revision)` unique for new
  versioned events. Legacy event pair versions remain null rather than invented.
  Human actions increment candidate review_revision atomically with event insertion.

### Normative `(event_schema_version, action)` CHECK matrix (M3)

| `event_schema_version` | `action` | `resulting_*_revision` | `assessment_snapshot` | `impact_snapshot` | `redirect_transition` | `classification_event_id` | `consolidation_event_id` | `pair_review_revision` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `NULL` (legacy only; new inserts blocked by `NOT VALID` check) | `confirmed_same`, `confirmed_distinct`, `consolidated`, `reversed` | `expected + 1` | `NULL` | `NULL` | `NULL` | `NULL` | `NOT NULL` iff `reversed` | `NULL` |
| `1` | `classified_same`, `classified_distinct` | `= expected` | `NOT NULL` | `NULL` | `NULL` | `NULL` | `NULL` | `>= 1` |
| `1` | `consolidated` | `expected + 1` | `NULL` (references `classification_event_id`) | `NOT NULL` | `NOT NULL` | `NOT NULL` | `NULL` | `>= 1` |
| `1` | `reversed` (of new consolidation) | `expected + 1` | `NULL` | `NOT NULL` | `NOT NULL` | `NULL` | `NOT NULL` (points to new consolidation) | `>= 1` |
| `1` | `reversed` (of legacy consolidation) | `expected + 1` | `NULL` | `NOT NULL` | `NOT NULL` (edge inspected/cleared now) | `NULL` | `NOT NULL` (points to legacy row) | `>= 1` |

New-format `confirmed_same` and `confirmed_distinct` rows are forbidden by this
matrix. Service checks remain mandatory alongside SQL constraints to confirm that
`classification_event_id` points to a valid unreversed `classified_same` event of
the same pair and that `consolidation_event_id` points to an unreversed
`consolidated` or legacy `confirmed_same` event of the same pair.

### Classification vs. active consolidation state separation (H3)

Pointer columns (`current_classification_event_id`,
`active_consolidation_event_id`), `event.action`, and `Competition.duplicate_of_id`
are authoritative for **all** mutation, overlap, reversal, and queue decisions.
`DuplicateCandidate.review_state` is a synchronized summary column: existing
legacy rows stay untouched, and new workflows **never** write `'confirmed_same'`
or `'confirmed_distinct'` to `review_state`.

| Scenario | Latest event `action` | `review_state` summary | `current_classification_event_id` | `active_consolidation_event_id` | Derived API `lifecycle_status` |
| --- | --- | --- | --- | --- | --- |
| Never reviewed | none | `pending` | `NULL` | `NULL` | `pending` |
| Legacy consolidated | legacy `confirmed_same` / `consolidated` | `confirmed_same` (unchanged) | `NULL` | reconciled legacy UUID if unambiguous, else `NULL` | `active_consolidation` or `legacy_unverified` |
| Legacy distinct | legacy `confirmed_distinct` | `confirmed_distinct` (unchanged) | `NULL` | `NULL` | `legacy_unverified` |
| Legacy reversed | `reversed` (of legacy row) | `reversed` | `NULL` | `NULL` | `reversed_re_review_required` |
| New classified same (unconsolidated) | `classified_same` | `classified_same` | UUID of classification | `NULL` | `classified_same` (or `stale_classification`) |
| New classified distinct | `classified_distinct` | `classified_distinct` | UUID of classification | `NULL` | `classified_distinct` (or `stale_classification`) |
| New active consolidation | `consolidated` | `consolidated` | UUID of authorizing `classified_same` | UUID of consolidation | `active_consolidation` |
| New reversed | `reversed` | `reversed` | `NULL` | `NULL` | `reversed_re_review_required` |

**Complete consumer inventory to update (backend and frontend):**

*Backend (`apps/api/app/`):*
- `models.py:868` — `ck_duplicate_candidates_review_state` (replace to add new summary values; keep legacy values intact).
- `models.py:897` — `ck_duplicate_decision_action` (replace to add `classified_same`, `classified_distinct`).
- `models.py:938` — `uq_duplicate_decision_pair_consolidated` (replace; enforce one active cycle via candidate pointer + CAS).
- `review/duplicates.py:32-36` — `pending_candidates()` filters `review_state == "pending"` (must surface stale, reversed, and legacy-unverified pairs) and omits `DuplicateCandidate.competition_b_id` from `ORDER BY` (deterministic tie-break required).
- `review/duplicates.py:170` — `candidate_detail()` `can_reverse` check (`item.action in {"confirmed_same", "consolidated"}`).
- `review/duplicates.py:235` — `_has_overlapping_same_decision()` (`review_state.in_(("pending", "confirmed_same"))`).
- `review/duplicates.py:271, 283, 299, 311, 317` — `decide()` treating `confirmed_same` and `consolidated` identically.
- `review/duplicates.py:328` — `decide()` writing `resulting_state = "confirmed_same" if action == "consolidated" else action`.
- `review/duplicates.py:361, 394` — `reverse()` checking `event.action not in {"confirmed_same", "consolidated"}`.
- `review/duplicates.py:428` — `reverse()` querying `DuplicateCandidate.review_state == "confirmed_same"`.
- `review/schemas.py:74, 82, 84` — `DuplicateDecisionRequest` using `Literal["confirmed_same", "confirmed_distinct"]`.
- `review/router.py:36-128` — list/detail GET routes (ungated coherent read-only snapshots), separated decision/consolidation/reversal routes, and broad `except Exception` handlers (`:89-91`, `:125-127`) which currently collapse `CoordinationError` into generic HTTP 503.

*Frontend (`apps/web/src/`):*
- `components/duplicate-review.tsx:76-103`, `:156`, `:176-177`, `:186-200` — hardcodes `"confirmed_same" | "confirmed_distinct"` actions and renders raw `matching_signals`, `observed_value`, and `excerpt` without redaction.
- `lib/discovery-review.ts:137`, `:164`, `:169-170` — hardcodes `"confirmed_same" | "confirmed_distinct"` client types and confirmation prompt helpers.

Add a unique `(id, candidate_a_id, candidate_b_id)` event key for same-pair composite
references from candidate pointers and event references. Pointers are nullable to
avoid an insert cycle.

**Circular composite FK ordering (migration safety):** because
`duplicate_decision_events` already references `duplicate_candidates`
(`models.py:924-927`, `ON DELETE RESTRICT`), adding same-pair composite FKs from
`duplicate_candidates` (`current_classification_event_id`,
`active_consolidation_event_id`) back to `duplicate_decision_events` creates a
circular FK. In the migration:

- **Upgrade:** (1) add nullable pointer columns to `duplicate_candidates`;
  (2) add the unique constraint `(id, candidate_a_id, candidate_b_id)` on
  `duplicate_decision_events`; (3) add the composite pointer FKs via explicit
  `op.create_foreign_key()` **after** both tables and the unique key exist
  (relying on PostgreSQL `MATCH SIMPLE` so `(NULL, a_id, b_id)` passes).
- **Runtime writes:** create/retain candidate, insert and flush its new event,
  then compare-and-set pointers/version in the same transaction. On
  classification replace `current_classification_event_id` only; on consolidation
  retain that pointer and set `active_consolidation_event_id`; on reversal clear
  both pointers. A reversed pair remains visibly `reversed_re_review_required`.
- **Downgrade:** run all refusal checks first; only if safe to downgrade, drop
  the two composite pointer FKs on `duplicate_candidates` **first**, then drop
  the unique `(id, candidate_a_id, candidate_b_id)` constraint, pointer columns,
  and remaining new objects in reverse dependency order.

No impact-token table is required. Its version comes from the canonical schema and
durable dependency vector; store the accepted impact audit context in the action
event. Do not increment pair.review_revision for automated assessment invalidation
or pending detection updates; assessment versions/impact membership handle those
changes without letting generation rewrite human decisions.

Stale, reversed, legacy-unverified and active-consolidation status are explicit API
assessment/lifecycle fields, not reinterpretations of `confirmed_same`. Generation
cannot change these pointers or decision summaries.

Migration must preserve every existing event, reason, revision and timestamp,
including historical direction being unknown where it was never recorded.
Do not fabricate missing historical evidence snapshots. Legacy classifications
without a verifiable basis cannot authorize new consolidation; require explicit
re-review. Initialize an active legacy consolidation pointer only when exactly one
unreversed historical consolidation agrees with the actual redirect; otherwise
flag for inspection and block new actions. Legacy active reversals must remain
possible under their original revision/topology safeguards. New classification
pointers start null unless backed by a genuine new-style event.

A successful legacy reversal appends a new-format reversal event only after the
legacy checks pass. Its direction describes the edge actually inspected and cleared
now, and references the legacy consolidation; it does not backfill that old event.
This is the explicit exception to comparing a reversal payload with an old
consolidation's nonexistent payload. Clear the reconciled active pointer, require
new classification and preserve the legacy event unchanged. A new consolidation
can never cite a legacy snapshotless classification as authorization.

Do not rewrite legacy numeric scores or signal versions. Plan a rolling-deployment
compatibility boundary: old review handlers must not continue writing under the new
semantics. Drain review writes during migration/deployment if necessary. Downgrade cannot
safely erase new histories or restore a one-event uniqueness rule after
reconsolidation; `downgrade()` must **refuse** (raising an explicit error
before dropping any schema object) whenever any of the following exists:

- Any `duplicate_decision_events` row with `event_schema_version = 1`.
- Any row in `duplicate_authorization_epochs` or `duplicate_assessment_changes`.
- Any `competitions` row with `assessment_revision > 0`.
- Any `duplicate_candidates` row with `review_revision > 0` or a non-legacy
  `review_state` (`classified_same`, `classified_distinct`, `consolidated`,
  `reversed`).

When refused, use a separately reviewed recovery plan. No migration is executed
by this specification.

## 10. API and UI changes proposed

Inspect and extend `review/router.py`, `review/schemas.py`, `review/duplicates.py`,
`competition_mutations.py` and the existing duplicate review frontend. Exact new
route names are implementation-planning details; do not pretend they already exist.

Separate classify, consolidate and reverse operations and request schemas. Replace
the current "Confirm same and consolidate" interaction. Queue/detail responses
must include priority and its algorithm, original detection context versus current
assessment, latest classification ID, pair review version, validity and change
reasons, active/reversed consolidation history, allowed actions and blocking reasons.

Same classification shows a separate, initially unconfirmed consolidation action.
The survivor is never preselected by score. Stale and legacy-unverified assessments
disable consolidation and show old/new comparisons. Preserve reason/history across
reloads; stale submissions return 409 with safe refresh guidance. Never replay a
decision automatically after refresh. Use keyboard-accessible confirmation and
focus/error announcements; do not encode conflict solely by color.

Review access remains administrator-only. Public endpoints and student lists must
not expose administrative evidence, authorization details or private records.

### Shared authorization-aware serialization

**Existing gap:** `review/duplicates.py:68-178` returns stored signals and observed
values/excerpts directly, and `duplicate-review.tsx:159-182` renders them. That is
not the proposed current-authorization behavior.

Introduce one proposed review projection/resolver used for current evidence,
historical assessment/change snapshots, detection signals, values, excerpts and
source links. It must:

1. Authenticate the administrator, resolve actual competition/source/evidence or
   canonical audit identity, and evaluate current field-level `internal_review`
   authorization plus applicable source/grant restrictions and epoch state. Stored
   permission decisions are history, never current permission.
2. For a value-derived signal, authorize every contributing value, including both
   interval endpoints, external-ID title provenance and canonical attribution. If
   any dependency is denied/unknown, withhold the compared values and any explanation
   text, excerpt or URL derived from them. Do not expose a value through a different
   JSON location after redacting its original evidence row.
3. Preserve only safe structural metadata: pair IDs, valid internal provenance IDs,
   event/action/version, redaction flag and fixed reason such as
   `current_authorization_denied` or `provenance_unresolved`. Never infer an actual
   missing source from free text or emit the denied old value in an error message.
   If an identity itself is restricted, return an opaque restricted-reference marker.
4. Return newly constructed allowlisted response objects, never raw stored JSON.
   Deeply project nested snapshots/signals; unknown historical schema returns
   `legacy_context_unavailable`, not unfiltered data. Do not mutate stored audit
   events to redact the response. Matching signals remain immutable historical
   detection context on reviewed pairs, not proof of present authorization.
5. Apply the same filtering to diff explanations, exports and safe diagnostics.
   Do not expose raw policy payloads or audit-note text. A derived priority based on
   restricted evidence is labeled historical/unverified, not a current supported
   claim. No per-user cached unredacted response may outlive its authorization epoch.

Build bounded admin assessment/impact responses inside an **ungated** read-only
`REPEATABLE READ` transaction with explicit UTC evaluation time. Existing `get_db()`
only yields a normal Session; it guarantees neither this isolation nor read-only
mode. Introduce a dedicated duplicate-review read dependency, configuring connection
isolation and PostgreSQL read-only mode before the first statement, including
administrator authentication. Its administrator dependency and GET handler must
share the same FastAPI-cached Session. Never change isolation after authentication
has already started a transaction. Do not change general `get_db()` or the existing
`READ COMMITTED` coordinated writer dependency.

Do not acquire the global exclusive writer advisory lock on GET endpoints. End
and close the read transaction on success, failure, or cancellation; never retain
it while a user decides. Verify database-enforced write rejection, coherent reads
across concurrent commits, shared authentication/session identity, read settings
not leaking to pooled writer connections, and reads proceeding while the writer
gate is held. This is new infrastructure, not an existing GET guarantee.

Read-only responses do not activate policies or mutate expired epochs. Changed
epochs, expired boundaries, unmatched policy bases, or incomplete required authority
make the assessment unusable and prevent valid action-token issuance. Tokens use
authorized projections and durable dependency versions, not hidden denied values.
Every mutation independently enrolls the writer gate and recomputes the complete
assessment inside its coordinated transaction, regardless of what GET returned.

## 11. Verification evidence, tests and acceptance gates

**Existing baseline evidence (M5 resolved):**
`docs/COORDINATION_BASELINE_EVIDENCE.md` records 142 passing guarded PostgreSQL
tests, zero failures/skips, and disposable cleanup across coordination (25),
persistence (33), review (72), changes (3), and pipeline (9). It records the
`b41d749` base plus the then-uncommitted runner/test changes subsequently committed
at `e6d8599`. The recorded runner SHA-256 matches that checkpoint. This is retained
baseline execution evidence, not verification of new Phase 2 behavior.

`persistence_verification.py:673` now uses `ALLOWED_TEST_MODULES`, covering both
coordination and pipeline. `test_persistence_verification.py` includes contained
command success/failure tests for sanitized reporting. Do not reimplement this fix
or describe it as missing. Retain these regressions and execute new Phase 2
acceptance tests after implementation; the baseline is not a substitute.

Before relying on existing infrastructure, retain sanitized run evidence with HEAD,
command, exit code, counts, no unexpected skips, migration and exact cleanup result.
The existing guarded commands below are **not executed here**. They require a
separately authorized disposable environment. From `apps/api`:

```powershell
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite coordination
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite persistence
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite review
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite changes
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite pipeline
```

These verify the existing baseline, not proposed schema changes. Future migration
acceptance must use its exact reviewed revision, never an invented revision or
the persistent development database. Reuse existing independent-session guarded
fixtures, explicit commits and event/barrier synchronization. No timing-only proof.

The current runner performs upgrade and guarded current inspection, not the future
schema's downgrade/re-upgrade experiment. Once the Phase 2 migration has an actual
revision, add a dedicated disposable-only migration acceptance path (using the
same `compose.test.yaml` tmpfs PostgreSQL 17.6 container, ownership labels,
runtime verification, and fail-closed cleanup) that executes:

1. Upgrade to the previous revision (`c2f47a91d650`) and seed representative
   legacy `duplicate_candidates` / `duplicate_decision_events` rows (including
   unambiguous and ambiguous legacy consolidations).
2. Upgrade to the Phase 2 revision and verify byte-for-byte preservation of
   legacy columns, `CHECK (event_schema_version IS NOT NULL AND event_schema_version = 1) NOT VALID`
   rejection of new `NULL` inserts, circular composite FK enforcement, and
   exact refusal when attempting `downgrade()` with irreversible Phase 2 rows.
3. On a clean disposable instance upgraded with zero irreversible Phase 2 rows,
   verify safe `downgrade()` back to `c2f47a91d650` (including circular FK drop
   ordering) followed by re-upgrade to the Phase 2 revision.

Do not substitute a manual development-database command. Record exact HEAD,
revision, tests, exit code and ownership-checked cleanup for each run; stop on
failure/uncertain cleanup.

| Test group | Required acceptance cases |
| --- | --- |
| Retrieval/ranking | Each admitted rule; organizer/portal/title/deadline-only negatives; external IDs across registries; series IDs excluded; exact event URL; 0.92 boundary; contradictions retained; Low does not bypass eligibility; oldest-first ties. |
| Provenance | Competition/source mismatch; namespace mismatch; denied field; revoked selected evidence cannot fall back to canonical; verified submission versus unlinked manual evidence; no publisher/organizer confusion; no private data. |
| Dates/conflicts | Inclusive boundary overlap; UTC equivalent timestamps; mixed precision and incomplete intervals indeterminate; rescheduling; differing editions/regions/tracks; authoritative conflicts never cherry-picked. |
| Signal persistence | Deterministic witness/order; full structured value comparison; excerpt-only repeats; exact size boundary; oversize fails observably; reviewed pairs completely unchanged by generator. |
| Classification | Same and distinct change no canonical/publication/redirect state; reason required; all version tokens enforced; immutable snapshot/history; unauthorized actor rejected. |
| Staleness | New material evidence without Competition revision change; selected/superseded/authorization changes; same-value repeated observation; irrelevant revision requires renewed confirmation only; old/new safe explanation; unavailable evidence blocks consolidation. |
| Concurrent humans | Two classifiers with the same expected version: one succeeds; classification versus consolidation and reversal versus consolidation in both orderings; stale request never redirects. |
| Transitive | B -> A invalidates B-C; no automatic A-C decision; explicit A-C re-review; long-chain and cycle rejection; safe D -> A; pending overlap visible but not identity proof. |
| Reversal | One reversal per active event; preserved historical same state; fresh review before reconsolidation; multiple cycles; replayed/old reversal cannot undo a newer cycle. |
| Atomicity | Inject failures after redirect/revision/pointer/event writes; all roll back; source/evidence/Saved/Pipeline/note/history unchanged; a user with both records suffers no uniqueness collision. |
| Coordination | Both orders of generation versus classification/consolidation/reversal/evidence acceptance/rejection/organizer approval/approved change; gate held across savepoint rollback; release on outer commit/rollback; multiple persistence calls; late enlistment rejected; fatal errors not swallowed. |
| Generation | Independent source URLs create one unordered pair; pending signal merge deterministic; reviewed pair untouched; matching failure rolls back source/evidence/timestamp in candidate savepoint; later recoverable candidate can succeed. |
| Migration/legacy | Existing same events still mean consolidation; historical snapshots not invented; legacy reverse works; inconsistent legacy pointers blocked; cross-pair references rejected; new action revision constraints; downgrade refusal preserves new history. |
| API/browser | Separate buttons and confirmation; 409 refresh without replay; stale evidence explanation; review queue includes stale/reversed records; no private/public visibility regression. |

The following additional cases are mandatory for the audit corrections; these are
future tests, not claims of execution:

| Correction | Specific acceptance cases |
| --- | --- |
| Durable invalidation | Canonical A -> B -> A across commits and within an outer transaction; relevant evidence selected -> superseded -> same-value replacement; registry allow -> deny -> identical allow; expiry then renewal; old classification remains unusable. Savepoint rollback restores both mutation and version/event. Irrelevant excerpt/timestamp/category changes do not invalidate. |
| Change explanation | Equal present/old values after a revert still show the intervening versioned change events; removed source/evidence retains permitted before context; no fabricated legacy change history. |
| Direction and cycles | B -> A, reversal, A -> B, reversal each retain exact independent direction/revisions/classification; old reversal cannot clear newer edge; legacy direction stays unknown in original event. |
| Exclusive priority | A positive fixture reaches each of the four bands exactly once; related-edition pair cannot also be Medium; changing priority does not change eligibility. |
| Impact confirmation | New overlapping pending pair, new B-C classification, replacement/defer state or topology change between GET and POST invalidates token while A-B revisions can remain unchanged; forged payload/token never bypasses server recomputation; same canonical input gives identical token. |
| New reversal | B -> A and independent D -> A; reverse B only using current revisions; D remains intact. Incoming edge to B, redirected A or wrong active UUID blocks. Legacy path retains its strict revision/overlap checks. |
| Determinism | Unicode compatibility/case-fold fixtures, punctuation/combining marks, empty sets, exact Jaccard boundary, year/ordinal ambiguity, all null provenance orderings, date UTC equivalence, URL query/path distinctions and malformed policy templates. Same input produces byte-identical JSON. |
| Pending updates | Replace current witnesses rather than accumulating history; withdrawn witness disappears from current pending assessment; identical re-detection causes no update; old algorithm version is not silently rewritten; reviewed row remains unchanged. |
| Authorization serialization | Revoke after storing an evidence value, signal and assessment; all three redact values/excerpts/URLs, including nested interval provenance and fixed explanations. Unknown historical schema fails closed. Unauthorized selected evidence cannot leak through canonical fallback. |
| SQL failures | Inject disconnect/class 08, 40P01, 40001, 55P03, 57014, 25P02 and unknown driver error; outer transaction poisoned, no later source runs, supported commit rejected. Allowlisted candidate constraint failure rolls back only savepoint and next candidate succeeds. Failed savepoint rollback is fatal. |
| New schema | Subject/version uniqueness, same-pair references, JSON direction checks, required new fields, no new legacy-null inserts, event-first pointer update ordering, monotonically increasing counter/policy epochs and immutable history. |
| Migration recovery | Existing events byte-for-byte equivalent in their original columns; no guessed direction/snapshots; mixed legacy/new reversal history; downgrade allowed only while safely representable and refused when new-format events, epoch/change rows, `assessment_revision > 0`, `review_revision > 0`, or non-legacy `review_state` values exist. |
| Pre-commit expiry hook (H1) | Delayed caller-owned `session.commit()` and `CoordinatedTransaction.commit()` after `valid_until` passes fail closed with fixed `Failure` category without rolling back caller work; registered checks survive joined Session closure and clear only on physical-root completion so pooled connections never inherit stale checks; valid pre-expiry commits succeed. |
| Canonical attribution (H2) | Registry-sourced fields require active registry + evidence authority; approved submission organizers emit `organizer_match`; manual `CompetitionOrganizer` rows without submission/evidence authority resolve to `unknown`; `CompetitionChangeEvent` matches only when `before_values[col] != after_values[col]` and `after_values[col]` equals current canonical value and no denied selected evidence controls the column. |
| State separation (H3) | Every updated consumer in the full backend/frontend inventory (including `pending_candidates()` filter + `competition_b_id` tie-break, `router.py`, `duplicate-review.tsx`, and `discovery-review.ts`) reads pointer columns and `event.action`, never `review_state = 'confirmed_same'`; new `classified_same` writes `review_state = 'classified_same'` and `active_consolidation_event_id = NULL` and never blocks overlap as active consolidation; legacy `confirmed_same` rows remain untouched and report `active_consolidation` or `legacy_unverified`. |
| `assessment_revision` integration (H4) | Direct caller edit to `assessment_revision` raises `CanonicalMutationError` in `_pending_canonical()`, `canonical_write()`, and `canonical_write_pair()`; internal helper increments once per material write/redirect; `reject_evidence()` and other material evidence transitions increment once; `_refresh_existing_source()` increments only on newly inserted distinct structured material evidence and never on exact repeats or `last_observed_at`-only updates (and `last_observed_at`-only updates do not trigger canonical flush protection). |
| Exact UTC expiry boundaries (M1) | Explicit UTC `today=eval_time.date()` passed across host timezone offsets (covering `registry.py:1385` and `:1613`) with `trigger=None` for `store`/`internal_review`; `audit.next_audit_due` invalid at `00:00:00Z` on due date; `grant.expires_on` (enforced via `:617-623` whenever `grant.status == "granted"`) valid through `23:59:59.999999Z` and invalid at `00:00:00Z` the next day; `contact_url_checked_on` valid on day 90 and invalid at `00:00:00Z` on day 91; `valid_until = min(...)` enforced. |
| Sentinel epochs & change log (M2) | Source-wide revoke-and-restore increments `("registry", <id>, "__source__")` and invalidates dependent classifications without fanning out across fields; `approved_submission` uses `"__source__"` for approval/revocation only; `canonical_change` has no `"__source__"` sentinel; registry-wide `contact_url_checked_on` or manifest update increments `("registry", "global", "__registry__")`; `DuplicateAssessmentChange` XOR check rejects both-null and both-populated subjects; partial unique indexes reject duplicate `(subject, new_version)`. |
| CHECK matrix & legacy reversal (M3) | Every row of the `(event_schema_version, action)` matrix enforced in PostgreSQL; `CHECK (event_schema_version IS NOT NULL AND event_schema_version = 1) NOT VALID` explicitly rejects new legacy-`NULL` inserts; circular composite FKs create/drop cleanly in upgrade/downgrade tests; `consolidated` requires `assessment_snapshot IS NULL`; legacy reversal rejects missing/stale `dup-reversal-impact-v1:` token and appends `event_schema_version = 1` reversal with `classification_event_id = NULL`; all new events enforce `pair_review_revision >= 1`. |
| Exact-host URL & strict RFC3339 | Subdomain of an allowed official host is rejected (exact-host equality only, not `_host_allowed()` suffix match); non-RFC3339 strings (space separator, naive timestamp, leap second `:60`, >6 fractional digits) are rejected by the pre-parse regex before `fromisoformat()`. |
| Unicode NFKC compatibility | Explicit tests for superscript/subscript digits (`²`, `₂`), Turkish dotted `İ` (`U+0130`), and German sharp `ß` under Unicode 14.0.0 NFKC + full casefold + NFKC. |
| Ungated coherent GETs | Admin GET assessment/impact endpoints execute in an ungated `REPEATABLE READ` read-only transaction without acquiring `pg_advisory_xact_lock(0x46594E44, 1)` (verified concurrently while a writer holds the gate); mutation endpoints independently acquire the gate and recompute. |
| Discovery pre-gate TOCTOU & fatal DB errors | `persist_candidates()` revalidates `store`/`internal_review` (with explicit UTC `today=eval_time.date()`) after acquiring coordination enrollment; injected fatal SQLSTATEs poison enrollment and propagate without being swallowed as candidate-local errors. |
| `Low`-band reachability (M4) | Two 24+-token titles differing by one year/edition token (`I >= 23`, `U = I + 2`) pass `0.92` and route to `Low` when otherwise eligible; short year/edition pairs fail `0.92` and remain excluded; policy-declared `region`/`track` captures on distinct occurrence IDs/URLs route to `Low` only when independently eligible. |
| Runner outcome reporting (M5) | Offline test confirms `persistence_verification.py:673` emits sanitized `module::test_name OUTCOME` lines for `COORDINATION_MODULE` (and `PIPELINE_MODULE` if included) with zero raw stdout/stderr/exception leakage; retain the existing sanitized reporting regressions and recorded baseline; add new Phase 2 acceptance evidence. |

## 11.1 Audit-finding traceability

| Finding | Revised sections | Existing support | Remaining assumption/dependency |
| --- | --- | --- | --- |
| Durable change-and-revert invalidation | 4, 9, 11 | General revisions, evidence/change audit, coordination gate | New assessment counter, authorization activation/epochs and explainable change events; complete writer integration required. |
| Missing consolidation direction | 5, 9, 11 | Ordered pair, action/revision columns and reversal FK | Required new action payload and legacy/new dispatch not implemented. |
| Unreachable Low band | 2, 3, 11 | Numeric score range only | New exclusive branch/rule evaluator and policy fixtures. |
| Unconfirmed overlap impact | 5, 6, 9, 11 | Gate, row locks and pair identity | Server assessment/token builder, pair versions and complete affected-set enumeration. |
| Reversal compatibility | 5, 7, 9, 11 | Strict legacy reverse() and one-hop checks | New-format reversal must not reuse blanket legacy overlap/revision conditions. |
| Nondeterministic contract | 2, 3, 11 | Existing structured evidence and source URL normalization | Unicode compatibility, reviewed occurrence manifests, precise serializer and bounded query implementation. |
| Restricted history display | 3, 10, 11 | Registry authorization evaluators and administrator authentication | One shared deep serializer and provable canonical attribution; current raw rendering must change. |
| Raw DB errors swallowed | 6, 11 | CoordinationError, poison/commit guard, candidate savepoints | Structured SQLSTATE classifier, constraint allowlist and fatal executor propagation. |
| Incomplete migration proposal | 9, 11 | Existing constraints named in section 9 | Reviewed DDL/backfill/insert guard and disposable migration tests. |
| Recorded coordination baseline/diagnostics (M5 resolved) | 11 | Guarded suites and ALLOWED_TEST_MODULES reporting exist; committed baseline records 142 passes | Completed at this checkpoint; see COORDINATION_BASELINE_EVIDENCE.md. New Phase 2 behavior still needs acceptance evidence. |
| Pre-commit authorization-expiry hook (H1) | 4, 6, 11, 12 | `CoordinatedTransaction.commit()` and `_before_commit()` verify root + advisory lock only | Minimal opt-in root-bound pre-commit check hook in `competition_coordination.py` + PostgreSQL expiry tests. |
| Canonical attribution for organizers and change events (H2) | 3, 11 | `snapshot()` omits `organizers`; `CompetitionChangeEvent` lacks changed-columns list | Four-rule attribution matrix; manual `CompetitionOrganizer` resolves to `unknown`; optional future provenance columns out of v1 scope. |
| Classification vs. consolidation state separation (H3) | 5, 9, 11 | Legacy `confirmed_same` overloaded across backend (`models.py`, `duplicates.py`, `schemas.py`, `router.py`) and frontend (`duplicate-review.tsx`, `discovery-review.ts`) | Pointer columns authoritative; expand `ck_duplicate_candidates_review_state`; update full backend/frontend inventory including `pending_candidates()` filter + `competition_b_id` tie-break. |
| `assessment_revision` mutation integration (H4) | 4, 9, 11 | `_pending_canonical`, `canonical_write`, `canonical_write_pair` restrict columns; `_refresh_existing_source` and `reject_evidence` bypass `canonical_write`; `last_observed_at` flagged on existing `CompetitionSource` | Internal `ContextVar`-guarded increment helper; exempt `last_observed_at`-only updates; integrate all material writers including `reject_evidence()`. |
| Exact UTC expiry boundaries (M1) | 4, 11 | `registry.py:1449-1450`, `:617-623`/`:1458-1461`, `:1511-1512`; `:1385` and `:1613` default to local `date.today()` | Explicit UTC `eval_time`, `today=eval_time.date()`, `trigger=None` for `store`/`internal_review`, and `valid_until = min(...)` (grant expiry always bounds when `granted`). |
| Sentinel epochs and change-log subject schema (M2) | 4, 9, 11 | No epoch or change-log table exists today | Canonical `("registry", "global", "__registry__")`; `"__source__"` scoped by `authority_kind` (none for `canonical_change`); 4-column XOR `DuplicateAssessmentChange` schema. |
| Constraint matrix and legacy reversal contract (M3) | 5, 9, 11 | Existing `ck_duplicate_decision_action`, `result_revisions`, `uq_duplicate_decision_pair_consolidated` | Full `(event_schema_version, action)` CHECK matrix, `CHECK (event_schema_version IS NOT NULL AND event_schema_version = 1) NOT VALID`, circular FK ordering, `pair_review_revision >= 1`, legacy reversal impact token. |
| Exact-host URL, strict RFC3339, NFKC compatibility | 3, 11 | `_host_allowed()` allows subdomains; bare `fromisoformat()` lenient | Exact-host equality check, pre-parse anchored RFC3339 regex, NFKC tests for superscript digits, `İ`, `ß`. |
| Ungated coherent read-only GETs | 10, 11 | `GET /admin/duplicates*` use `get_db` | `REPEATABLE READ` read-only GETs without global write gate; mutations recompute inside coordinated tx. |
| Discovery pre-gate auth & fatal DB errors | 6, 11 | `persistence.py:168-174` pre-gate auth with local date; `:309-317` broad catch | Revalidate after enrollment with explicit UTC `today`, SQLSTATE classifier poisoning fatal errors. |
| `Low`-band mathematical reachability (M4) | 2, 11 | `0.92` threshold only | Document `I >= 23` math for `U = I + 2`; defer any `0.92` relaxation decision outside v1. |

## 12. Implementation plan, risks and final disposition

**Recommended implementation dependency order:**

1. Preserve the completed reporting fix and recorded 142-pass baseline. Review
   occurrence-scope manifests and perform a separately authorized read-only legacy
   data preflight before migration. New Phase 2 tests remain mandatory.
2. Pure deterministic matching/assessment core: text normalization (with explicit
   `unicodedata.unidata_version == "14.0.0"` runtime assertion), integer Jaccard,
   year/ordinal/date/URL rules, policy template validator, canonical JSON, and
   exclusive four-band priority evaluator.
3. Schema migration and models: `assessment_revision`,
   `DuplicateAuthorizationEpoch`, `DuplicateAssessmentChange` (4-column XOR
   schema), `review_revision` and event pointers, expanded
   `ck_duplicate_candidates_review_state` and `ck_duplicate_decision_action`,
   `(event_schema_version, action)` CHECK matrix, `NOT VALID` legacy-`NULL` guard,
   queue/partial indexes, and strict `downgrade()` refusal checks.
4. Coordination and material-writer integration: minimal opt-in pre-commit
   precondition/expiry hook in `competition_coordination.py` (H1) and internal
   `ContextVar`-guarded `assessment_revision` helper across `_pending_canonical()`,
   `canonical_write()`, `canonical_write_pair()`, `write_canonical_fields()`,
   `_refresh_existing_source()` (H4), and organizer/evidence/source writers.
5. Policy activation and shared authorization-aware serializer: coordinated epoch
   activation entry point (including `"__source__"` and `"__registry__"` sentinels),
   explicit UTC `today=eval_time.date()` evaluation, four-rule canonical attribution
   resolver (H2), and deep allowlisted redaction serializer.
6. Separated human workflows: classify (`classified_same` / `classified_distinct`),
   consolidate (with `dup-impact-v1:` token and immutable `redirect_transition`),
   and legacy/new reversal (both requiring `dup-reversal-impact-v1:`), updating all
   10 verified `confirmed_same` / `confirmed_distinct` consumers (H3).
7. Admin API and duplicate-review UI: separate actions, explicit unconfirmed
   consolidation, stale/reversed/legacy-unverified lifecycle display, and 409
   refresh without automatic replay.
8. Discovery generation integration (kept disabled until stages 1–7 pass):
   structured SQLSTATE classifier, constraint allowlist, and fatal executor
   propagation.
9. Guarded PostgreSQL verification: concurrency races, pre-commit expiry on
   delayed commits, sentinel epoch invalidation, full CHECK matrix, legacy/new
   reversal, failure injection, and disposable migration downgrade/recovery tests.

Files expected to change later include `app/models.py`, a new reviewed migration,
`app/competition_coordination.py` (minimal opt-in pre-commit hook only),
`app/competition_mutations.py`, `app/review/duplicates.py`,
`app/review/schemas.py`, `app/review/router.py`, a new matching/assessment module,
`app/discovery/persistence.py`, `app/database.py` (dedicated read dependency), duplicate-review frontend/client and focused tests.
Material-version integration also necessarily touches relevant evidence, organizer,
and submission/approved-change writers; registry policy activation needs a
reviewed entry point. These are future work, not permission to change those files
in this documentation task. The coordination gate itself is reused, extended only
by the minimal opt-in pre-commit precondition hook described in section 4 (H1).
Re-audit writer participation for any newly introduced mutation path. This
document changes none of those files.

**Remaining unresolved decisions (cannot be resolved from repository inspection alone):**

- Whether to keep the provisional `0.92` title Jaccard threshold or introduce a
  separate related-event discovery rule for short year/edition pairs (M4).
- Exact reviewed occurrence-scope and official-target policy manifest contents for
  each approved registry source.
- Live legacy database preflight counts (existing `duplicate_candidates` /
  `duplicate_decision_events` rows, unreversed legacy consolidations matching
  current redirects, and any anomalous chains).
- Whether future phases should add organizer provenance columns or include
  `organizers` in `competition_changes/service.py` `snapshot()` (H2; currently out
  of v1 scope).
- M5 is resolved: both modules are included; no reporting-scope decision remains.
- Exact new HTTP route names and response field shapes for separated classify,
  consolidate, and reverse endpoints.

Remaining risks/approval points:

- Coordination baseline execution evidence is recorded; new Phase 2 verification is still required.
- The proposed migration, pointer/constraint design and legacy-data preflight need
  independent review before execution; no live legacy data was inspected here.
- Registry occurrence scope, URL specificity and manual canonical provenance may
  be unavailable. Treat unknowns conservatively and report retrieval gaps.
- Title threshold and ordinal encoding are deterministic proposals, not empirical
  quality claims. Evaluate labeled real occurrence/edition pairs before tuning.
- Low priority is limited to already eligible related-event context. Broader series
  recommendations remain out of scope.
- The specified size/row bounds need capacity validation, not arbitrary silent
  adjustment. Never hide conflicts to fit a payload or a query cap; surface incomplete
  assessment and block human consolidation when assessment is incomplete.
- Out-of-band policy changes and nonparticipating writers are outside the gate's
  guarantees. Prevent unsupported write paths operationally and test supported ones.
- A trustworthy UTC clock and coordinated policy activation are prerequisites.
  Clock rollback or unreported external revocation cannot be repaired by snapshot
  comparison; suspend duplicate mutations and reconcile durable epochs after a
  detected clock/activation incident. No claim is made about unknowable external changes.
- Private records deliberately stay on original competitions. No automatic record
  transfer, note merge or deletion is authorized.

Final design check: no automatic merges; no score-as-proof; no historical event
rewrite; no stale-classification reuse; no redirect chains/cycles; no transitive
identity inference; one atomic redirect/audit transaction; no private-data or
evidence destruction. These are acceptance requirements, not verified runtime claims.

**HOLD: TECHNICAL VERIFICATION REQUIRED**
