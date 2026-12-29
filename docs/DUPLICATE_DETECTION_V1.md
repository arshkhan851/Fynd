# FYND duplicate detection and generation v1

Specification revision: 2026-12-29. Repository inspected on `main` at
`8797cf798523dfc2d600f71b319a168ec5c45d60`.

This document is a design, not an implementation or a record of passing tests.
No existing duplicate-generation specification was found in the permitted
documentation locations. `docs/DISCOVERY_REVIEW.md` documents the existing
evidence-review interface, not this generation/classification contract.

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
| Coordination | `apps/api/app/competition_coordination.py:27`, `:277`, `:302` | Exclusive transaction gate, physical-root checks, supported external transaction handle, early enrollment and fatal-state handling exist. |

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
`title_similarity`; lower values emit no such signal. Empty token sets do not
match. Version the Unicode normalization, case folding and tokenization rules;
preserve year, edition, region and track tokens. Do not remove distinguishing
numbers or manufacture structured edition/region fields that the schema lacks.
The threshold is a provisional retrieval heuristic, not calibrated confidence.

Organizer corroboration prefers the same public `Organizer.id` through
`CompetitionOrganizer`. Exact normalized public names can be weak corroboration
when provenance is valid, but name equality alone does not establish identity.
`SourcePublisher` is not an organizer. Private organizer contact details are excluded.

| Approved band | Proposed deterministic evaluation |
| --- | --- |
| Critical | Strong occurrence ID or event-specific URL plus a material edition/date contradiction. |
| High | Strong occurrence ID or event-specific URL without that contradiction. |
| Medium | High title similarity with organizer or compatible event interval corroboration. |
| Low | An already eligible title-plus-organizer pair assessed as related-series/different-edition context, lacking a strong anchor and same-occurrence date support. |

Highest applicable band wins. Low is not an extra admission route for title-only
or organizer-only records. This narrow interpretation reconciles the approved
Low band with the approved minimum-connection rule. If broader series browsing
is wanted, it requires a separate product decision.

Within each band use original candidate `created_at`, then ascending pair IDs.
Do not bump creation time on repeated detection. No additive bonuses or penalties
are needed for v1. Contradictions are explicit review context, not hidden negative
weights. If the existing numeric `score` is retained, **proposed ordinal encoding**
is Critical 0.900, High 0.700, Medium 0.500, Low 0.300. These fit its existing
constraint and are not probabilities. API/UI expose bands, not percentages.
Legacy scores must not be silently interpreted as these bands. Version the new
ranking contract separately from historical algorithms; no production version
identifier or calibrated scoring table was established by this inspection.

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

Retain exactly one deterministic witness per signal type. Prefer selected evidence,
then authorized canonical attribution, then candidate evidence; break ties by
competition ID, source ID, evidence ID and canonical JSON value, with explicit
null ordering. Never use recency or random iteration order as a tie breaker.
Conflict detection examines the full eligible set before choosing a display
witness. A single witness is not the complete detection history or the complete
classification assessment. Show other current authorized evidence in review.

Serialize deterministically with a maximum 16 KiB detection envelope. Do not
truncate identifiers or necessary conflict provenance to fit. Oversized context
must yield a fixed, observable candidate-local failure and roll back the candidate
savepoint; do not silently present a partial assessment as complete. Durable human
assessment snapshots are a separate proposed field and must not be squeezed into
this detection bound. Define and test their own request/storage limit before
implementation; exceeding it must reject the decision, not discard evidence.

Generation may atomically update pending detection context using this deterministic
selection rule, but cannot alter any reviewed pair's score, signals, timestamps,
review state or decision history. A stale reviewed pair is resurfaced through its
derived validity status, not silently reopened by generation.

## 4. Classification validity and exact stale-state explanation

**Proposed durable assessment:** each new human classification event records a
schema-versioned snapshot of both competition revisions, material canonical
values, public organizer links, relevant evidence IDs/full structured values and
review states, source identities, current authorization outcomes/policy identity,
redirect topology, and the assessed conflicts plus the human reason. Store the
normalized comparison basis as well as identifiers; a hash alone cannot explain
what changed. Do not snapshot private contacts, credentials, Saved or Pipeline.

On detail retrieval and again inside every mutation transaction, recompute the
current assessment and compare it with the latest explicit classification snapshot.
Competition revision is a change trigger, not the sole validity criterion. Discovery
can append evidence without changing that revision. Enumerate current relevant
evidence so newly inserted IDs cannot escape the comparison.

| Change | Required behavior |
| --- | --- |
| Identity-bearing title, occurrence ID, official URL, organizer identity, edition/region/track or event dates change | Stale; explicit reclassification. |
| New structured evidence adds a material alternative/contradiction, even if not selected | Stale; review old/new values and provenance. |
| Selected evidence changes, becomes superseded/rejected, disappears, or authorization is denied/unknown | Stale or unverifiable; block consolidation. Equivalent replacement still requires re-review of its basis. |
| Redirect/consolidation/reversal changes either endpoint or its relevant component | Stale; explicit topology-aware re-evaluation. |
| Deadline/registration URL or descriptive facts change | Stale if used in the decision or carrying a new material occurrence distinction; otherwise renewed confirmation only. |
| Exact repeated observation, excerpt-only difference, `last_observed_at` advance | Not stale by itself. |
| Irrelevant canonical revision change, generic update timestamp | Fetch current revisions and renew explicit consolidation confirmation; do not relabel the historical decision. |

Do not allow a reviewer to hide automatically assessed material identity fields by
omitting them from the snapshot. Additional explicitly relied-upon facts join that
mandatory basis. If relevance cannot be determined safely, require re-review.

Return old/new values, provenance IDs, classification event ID and fixed reason
codes such as `material_evidence_added`, `authorization_changed`,
`canonical_identity_changed`, `redirect_topology_changed`. Where authorization now
forbids disclosure, show a restricted-value marker plus safe provenance/reason,
not the denied old text. Failure to verify validity blocks consolidation.

Validity is derived; the original event remains immutable. A new classification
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
review version and exact latest classification event ID. Verify that classification
is same-occurrence, current, authorized and unreversed; verify redirect topology,
existing publication safety rules and allowed endpoints. Perform redirect, both
competition revision increments, active-consolidation metadata and event insertion
in one transaction. Never copy arbitrary fields from source to survivor. A distinct,
stale, historical-only or unverifiable classification cannot authorize this action.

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
   current authorization, evidence and topology. Do not rely on stale ORM identity
   map values. Check all related pairs needed for the transitive decision.
5. Mutate and append audit events; condition candidate updates on expected review
   version and increment it once per human action. Commit only if this layer owns
   the root; caller-owned roots remain caller-owned.

For discovery, preserve existing URL advisory locking and candidate savepoints
inside the already enrolled outer root. Flush new source/evidence before matching;
on refresh match only when genuinely new structured evidence was appended. Pair
creation uses ascending IDs and PostgreSQL conflict handling. Update pending pairs
only under an explicit pending predicate/row lock; reviewed rows are unchanged.
Source/evidence, observation timestamp and candidate generation roll back together.

Candidate-local validation/serialization failure may roll back its savepoint and
allow later candidates to proceed. Coordination failure, deadlock, connection loss,
invalid root or rollback-required state is fatal, must propagate beyond broad batch
handlers and must not be counted as a successful recoverable candidate. No hidden
commit, root rollback or automatic review retry is allowed.

The gate coordinates participating writers only. SQL constraints, versions and
state checks remain necessary. Raw SQL, unsupported external commits, unintegrated
writers and out-of-band registry policy replacement are not made safe by this gate.
Use one immutable registry-policy snapshot per operation and recheck its identity
before committing. A file-policy change is not transactionally locked by PostgreSQL;
strict atomicity across such changes needs an operational policy-update protocol.
This is a stated limitation, not a claim of global deadlock prevention.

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

- Add `DuplicateCandidate.review_revision` (nonnegative bigint, default 0),
  `current_classification_event_id` and `active_consolidation_event_id` (nullable).
  These are explicit current pointers; event history remains append-only.
- Add to decision events a nullable versioned `assessment_snapshot` JSONB,
  nullable `pair_review_revision`, and nullable `classification_event_id` identifying
  the exact decision authorizing a new consolidation. New classifications require
  snapshots and pair versions. Use same-pair composite foreign keys for event
  pointers/references, backed by appropriate composite uniqueness; forbid cross-pair
  references. Validate referenced event action inside the locked transaction.
- Add distinct `classified_same` and `classified_distinct` event actions. Keep
  historical `confirmed_same`, `confirmed_distinct`, `consolidated`, `reversed`
  values and meanings. Do not rename historical same events as classification-only.
- Replace `ck_duplicate_decision_result_revisions` (`models.py:908`) with an
  action-aware constraint: new classification events keep Competition revisions
  unchanged; existing historical actions retain their +1 rule. New redirect and
  reversal actions still increment both revisions exactly once.
- Replace `uq_duplicate_decision_pair_consolidated` (`:934`), which currently allows
  only one historical same/consolidated event per pair. A pair may have several
  consolidation/reversal cycles. The locked candidate's single active pointer,
  pair-version compare-and-set and current redirect checks enforce one active cycle.
  Retain `uq_duplicate_decision_reversed_consolidation` to prevent double reversal.
- Preserve `ck_duplicate_decision_consolidation_reference`: reversal references its
  consolidation through the existing column; the new classification reference is
  separate. Add action-specific required/null rules for new references/snapshots.
- Make `(candidate_a_id, candidate_b_id, pair_review_revision)` unique for new
  versioned events. Legacy event pair versions remain null rather than invented.
  Human actions increment candidate review_revision atomically with event insertion.

The existing candidate review_state can remain a compatibility summary. Stale,
reversed, legacy-unverified and active-consolidation status are explicit API
assessment/lifecycle fields, not reinterpretations of `confirmed_same`. Generation
cannot change these pointers or decision summaries.

Migration must preserve every existing event, reason, revision and timestamp.
Do not fabricate missing historical evidence snapshots. Legacy classifications
without a verifiable basis cannot authorize new consolidation; require explicit
re-review. Initialize an active legacy consolidation pointer only when exactly one
unreversed historical consolidation agrees with the actual redirect; otherwise
flag for inspection and block new actions. Legacy active reversals must remain
possible under their original revision/topology safeguards. New classification
pointers start null unless backed by a genuine new-style event.

Do not rewrite legacy numeric scores or signal versions. Plan a rolling-deployment
compatibility boundary: old review handlers must not continue writing under the new
semantics. Drain review writes during migration/deployment if necessary. Downgrade
cannot safely erase new histories or restore a one-event uniqueness rule after
reconsolidation; refuse destructive downgrade once new-format data exists and use
a separately reviewed recovery plan. No migration is executed by this specification.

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

## 11. Verification evidence, tests and acceptance gates

**Verified repository fact:** `tests/test_competition_coordination_postgres.py`
contains real PostgreSQL lifecycle, blocking, timeout, external-owner and writer
serialization tests; `persistence_verification.py:39-60` includes a coordination
suite. Their presence is not execution evidence. No current-checkpoint coordination
execution report was located in the inspected permitted documentation. Older
Phase 3F/Pipeline evidence does not establish a pass after commit `8797cf7`.
No tests or services were run for this specification.

Before relying on existing infrastructure, retain sanitized run evidence with HEAD,
command, exit code, counts, no unexpected skips, migration and exact cleanup result.
The existing guarded commands below are **not executed here**. They require a
separately authorized disposable environment. From `apps/api`:

```powershell
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite coordination
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite persistence
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite review
.\.venv\Scripts\python.exe -B -m app.persistence_verification --execute --revision c2f47a91d650 --suite changes
```

These verify the existing baseline, not proposed schema changes. Future migration
acceptance must use its exact reviewed revision, never an invented revision or
the persistent development database. Reuse existing independent-session guarded
fixtures, explicit commits and event/barrier synchronization. No timing-only proof.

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

## 12. Implementation plan, risks and final disposition

Implement in independently reviewed stages: assessment/provenance pure functions;
migration and legacy compatibility; versioned classification; explicit consolidation
and reversal; current-state review API/UI; generation integration; guarded races and
failure injection. Keep generation disabled until human-action safeguards are ready.

Files expected to change later include `app/models.py`, a new reviewed migration,
`app/review/duplicates.py`, `app/review/schemas.py`, `app/review/router.py`, relevant
canonical mutation helpers, a new matching/assessment module,
`app/discovery/persistence.py`, duplicate-review frontend/client and focused tests.
Coordination infrastructure is reused, not redesigned. Re-audit writer participation
for any newly introduced mutation path. This document changes none of those files.

Remaining risks/approval points:

- PostgreSQL execution evidence at the coordination checkpoint is still required.
- The proposed migration, pointer/constraint design and legacy-data preflight need
  independent review before execution; no live legacy data was inspected here.
- Registry occurrence scope, URL specificity and manual canonical provenance may
  be unavailable. Treat unknowns conservatively and report retrieval gaps.
- Title threshold and ordinal encoding are deterministic proposals, not empirical
  quality claims. Evaluate labeled real occurrence/edition pairs before tuning.
- Low priority is limited to already eligible related-event context. Broader series
  recommendations remain out of scope.
- Snapshot size limits and complete current-evidence enumeration need measured
  bounds. Never hide conflicts to fit a payload or a query cap; surface incomplete
  assessment and block human consolidation when assessment is incomplete.
- Out-of-band policy changes and nonparticipating writers are outside the gate's
  guarantees. Prevent unsupported write paths operationally and test supported ones.
- Private records deliberately stay on original competitions. No automatic record
  transfer, note merge or deletion is authorized.

Final design check: no automatic merges; no score-as-proof; no historical event
rewrite; no stale-classification reuse; no redirect chains/cycles; no transitive
identity inference; one atomic redirect/audit transaction; no private-data or
evidence destruction. These are acceptance requirements, not verified runtime claims.

**HOLD: TECHNICAL VERIFICATION REQUIRED**
