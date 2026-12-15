# Kaggle adapter data contract, version 1

This contract describes the current official-client mapping in
`apps/api/app/discovery/kaggle.py`. The versioned fixture replay can be run offline with
`python -m app.discovery.kaggle_evaluation` from `apps/api`. It calls the same pure listing
mapper as the adapter and does not instantiate a Kaggle client, authorize a source, contact
Kaggle, use a database, or invoke a model. The fixtures are synthetic examples shaped like
the fields the adapter reads from its official-client competition objects; they are not
captured production responses.

## Fields read and mapped

| Kaggle listing property | Candidate representation | Persistence destination |
|---|---|---|
| `title` (required non-empty string) | `DiscoveryCandidate.title` | Pending `FieldEvidence(field_name="title")`; the title is not written to `Competition.title`. |
| `url` (required HTTPS URL on the configured Kaggle host allowlist) | `DiscoveryCandidate.source_url` | `CompetitionSource.source_url` and normalized URL; it is the listing/source page URL. |
| `ref` (optional string) | `DiscoveryCandidate.external_id`; invalid types and blank strings are omitted as `None`. | Included as `source_external_id` metadata in the title evidence JSON; there is no dedicated competition column. |
| Adapter constant | `publisher_name="Kaggle"`, `source_kind="aggregator"` | `SourcePublisher.name` and `CompetitionSource.source_kind`, derived by trusted adapter/registry context. |
| Adapter constant | `registry_source_id="kaggle"` on the returned batch | `CompetitionSource.registry_source_id`, supplied separately as trusted identity by the caller. |

Unrecognized listing properties are ignored. Missing/blank title or URL, unexpected required
types, and unsafe URLs cause that listing to be skipped. A malformed page-level `competitions`
value raises `KaggleMalformedResponseError`. Invalid optional `ref` values do not discard an
otherwise valid listing. Repeated listings are returned as repeated candidates by the mapper;
the adapter does not deduplicate inside a page or across pages. The persistence layer later
deduplicates normalized source URLs.

## Explicitly unavailable in this adapter

The adapter does not read deadlines, registration windows, event dates/duration, organizer per
competition, eligibility/participation rules, prizes, categories, topics, registration URLs,
or online/offline format. It must leave these values absent. The publisher label "Kaggle" is
source provenance and is not a claim about an event's organizer. Fynd has model/evidence
representations for several of these facts, but this adapter does not populate them.

## Fixture methodology and metrics

Dataset `apps/api/tests/fixtures/kaggle_data_contract_v1.json` contains labeled page/listing
cases for successful mappings, absent optional IDs, absent required values, malformed page
shape, duplicate listings, wrong types, and unsafe URLs. Expected labels specify exact candidate
rows or ordered skip categories.

The benchmark reports exact mapping per source field over the expected accepted listings (title,
URL, and external ID). An omitted prediction for an expected listing counts as a field mismatch.
Exact candidate-row mapping additionally includes adapter-supplied publisher and source-kind
metadata. Accepted-listing recall is the number of exact candidate rows divided by expected
candidates. Optional ID missingness is candidates with no output external ID divided by all
expected accepted candidates; it includes absent and malformed optional IDs. Invalid optional
field values are counted separately. Skip counts are measured per input listing, and malformed
page responses are counted separately per fixture. Duplicate URL count reports additional output
rows with a URL already seen earlier in fixture order.

These deterministic synthetic fixtures only verify contract mapping and fail/skip boundaries.
They do not measure real API compatibility, semantic correctness, source completeness, temporal
freshness, authorization approval, organizer identity, or production quality. Passing them is
not approval for live Kaggle execution. The registry currently leaves Kaggle in auditing state
without fetch/storage/review grants; this task does not alter that state.

## Capabilities needed for broader readiness

Before this source could support richer event records, Fynd needs an authorized source that
actually provides the missing facts, source-specific evidence for those facts, field-level
quality fixtures, and a reviewed contract for freshness and changed listings. Organizer
identification requires an event organizer field and evidence distinct from the source publisher.
Cross-URL duplicate detection and review also remain separate from this adapter's URL-level
deduplication.
