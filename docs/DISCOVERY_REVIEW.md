# Discovery evidence review

Open `/admin`, then **Discovery review** (`/admin/discovery`). This workspace
lists competitions with source records, including previously reviewed records.
It displays publication state and revision, canonical fields, source identity,
source check status, observations, excerpts, confidence and observation times.
Missing canonical values are labeled explicitly. Confidence is source metadata,
not a guarantee of correctness; freshness and conflicting evidence require review.

The new admin-only GET routes are `/api/v1/admin/evidence/competitions` (25 rows
per page, offset pagination) and `/api/v1/admin/evidence/competitions/{id}`.
They reuse the existing competition detail service. Evidence decisions use the
existing `/{evidence_id}/accept` and `/{evidence_id}/reject` routes under
`/api/v1/admin/evidence`. Acceptance sends the displayed expected revision.
No database migration or source authorization change is needed.

## Manual acceptance (not executed in the implementation task)

1. In an authorized disposable environment, ingest approved offline source
   fixtures through the existing ingestion path. Include competing field evidence
   and a record whose evidence has already been reviewed.
2. Sign in as an administrator; open the queue and use previous/next pages.
3. Open an opportunity; compare canonical values with each source and excerpt.
4. Cancel the acceptance confirmation: no request should be sent. Confirm an
   acceptance: inspect its expected_revision payload, canonical value and new revision.
5. Reject another candidate item; confirm its rejected state survives reload.
6. Open the same record in two sessions. Accept evidence in one, then attempt a
   decision from the stale session. Confirm 409, refreshed context, and no automatic retry.
7. Repeat as anonymous and non-admin users; expect 401/403 and no private records.
8. Test network failure, empty queue, narrow mobile layout and keyboard navigation.

## Administrative discovery lifecycle

After applying reviewed migration `f5a83b0d721c` through the guarded runner,
unpublished candidates support administrator approval, rejection and corrections.
POST `/api/v1/admin/evidence/competitions/{id}/decision` requires action
`approve`, `reject` or `correct`, an explicit expected_revision, and a nonblank
reason. Corrections use the existing strict change operations. Actor identity
comes only from authentication. Every operation increments revision once and
records pending, under-review and applied events with before/after snapshots in
the existing change audit. Requests identify administrators and contain neither
organizer submission references nor consent. Selected source evidence is retained
as superseded, with an explicit event; corrected values have manual provenance.

Discovery approval is not publication, organizer authorization or independent
fact verification. A decision applies only to its resulting revision. Another
correction or evidence acceptance makes it require review again. Repeat decisions
at the same revision conflict. Published/cancelled/removed records must use the
separate published-listing lifecycle. History is exposed through the admin-only
`/competitions/{id}/history` endpoint, including evidence decisions and change events.

Classification uses an explicit operational freshness assumption of 30 days from
observation: older evidence is stale; invalid/future timestamps are unverified;
differing active observations for the same field conflict. Acceptance alone never
produces a verified label. Missing canonical values remain labeled missing. No
independent verification attestation exists, so no field is labeled verified.

Manual acceptance must additionally exercise corrections, explicit clearing of
eligibility/timezone, reason validation, decision confirmation, revision conflict,
repeat-decision rejection, audit actor/timestamp/snapshots, and unchanged publication
and consent. The new migration and database transaction behavior have not been
executed in this implementation-only task. Browser acceptance remains outstanding.
