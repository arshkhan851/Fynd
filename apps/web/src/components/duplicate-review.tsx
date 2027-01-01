"use client";

import { useEffect, useState } from "react";

import {
  classifyDuplicate,
  confirmDuplicateAction,
  consolidateDuplicate,
  duplicateApi,
  DuplicateDetail,
  DuplicateFieldValue,
  DuplicateQueueItem,
  listDuplicateCandidates,
  ReviewApiError,
  reverseDuplicate,
  safeSourceUrl,
} from "@/lib/discovery-review";

function renderField(value: DuplicateFieldValue | undefined): string {
  if (value === undefined || value === null) return "Not recorded";
  if (typeof value === "string") return value;
  return `Restricted (${value.reason})`;
}

function renderQueueTitle(
  title: string | null,
  redacted: boolean | undefined,
  reason: string | null | undefined,
  id: number,
): string {
  if (redacted) return `Restricted (${reason ?? "restricted"})`;
  return title ?? `Competition ${id}`;
}

export function DuplicateReview({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [items, setItems] = useState<DuplicateQueueItem[] | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [offset, setOffset] = useState(0);
  const [detail, setDetail] = useState<DuplicateDetail | null>(null);
  const [survivorId, setSurvivorId] = useState<number | "">("");
  const [classifyReason, setClassifyReason] = useState("");
  const [consolidateReason, setConsolidateReason] = useState("");
  const [reversalReason, setReversalReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let active = true;
    listDuplicateCandidates(apiBaseUrl, offset)
      .then((page) => {
        if (!active) return;
        setItems(page.items);
        setHasMore(page.has_more);
      })
      .catch((cause: unknown) => {
        if (active) setError(cause instanceof Error ? cause.message : "Duplicate queue could not load.");
      });
    return () => { active = false; };
  }, [apiBaseUrl, offset, reload]);

  async function open(item: DuplicateQueueItem) {
    setBusy(true);
    setError("");
    setMessage("");
    setSurvivorId("");
    setClassifyReason("");
    setConsolidateReason("");
    setReversalReason("");
    try {
      setDetail(await duplicateApi<DuplicateDetail>(apiBaseUrl, `/${item.competition_a_id}/${item.competition_b_id}`));
    } catch (cause) {
      setDetail(null);
      setError(cause instanceof Error ? cause.message : "Duplicate details could not load.");
    } finally {
      setBusy(false);
    }
  }

  async function refreshCurrent() {
    if (!detail) return;
    const aId = detail.candidate.competition_a_id;
    const bId = detail.candidate.competition_b_id;
    setSurvivorId("");
    setClassifyReason("");
    setConsolidateReason("");
    setReversalReason("");
    setDetail(null);
    try {
      setDetail(await duplicateApi<DuplicateDetail>(apiBaseUrl, `/${aId}/${bId}`));
      setReload((value) => value + 1);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not refresh duplicate records.");
    }
  }

  async function classify(action: "classified_same" | "classified_distinct") {
    if (!detail || !classifyReason.trim()) return;
    if (!confirmDuplicateAction(action, null, classifyReason, window.confirm.bind(window))) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await classifyDuplicate(apiBaseUrl, detail.candidate.competition_a_id, detail.candidate.competition_b_id, {
        action,
        reason: classifyReason.trim(),
        expected_a_revision: detail.competitions[0].revision,
        expected_b_revision: detail.competitions[1].revision,
        expected_review_revision: detail.candidate.review_revision,
        expected_classification_event_id: detail.candidate.current_classification_event_id,
        assessment_digest: detail.assessment.assessment_digest,
      });
      setMessage(
        action === "classified_same"
          ? "Classification recorded as same occurrence. No redirect occurred; consolidation requires separate confirmation."
          : "Classification recorded as distinct occurrences. No redirect occurred.",
      );
      await refreshCurrent();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Classification failed. No automatic retry was made.");
      if (cause instanceof ReviewApiError && cause.status === 409) await refreshCurrent();
    } finally {
      setBusy(false);
    }
  }

  async function consolidate() {
    if (!detail || !consolidateReason.trim() || typeof survivorId !== "number") return;
    const impact = detail.consolidation_impacts[String(survivorId)];
    const classId = detail.candidate.current_classification_event_id;
    if (!impact || !classId || !impact.complete) {
      setError("Consolidation impact token is unavailable. Refresh the assessment first.");
      return;
    }
    const label = renderField(detail.competitions.find((c) => c.id === survivorId)?.fields.title);
    if (!confirmDuplicateAction("consolidated", label, consolidateReason, window.confirm.bind(window))) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await consolidateDuplicate(apiBaseUrl, detail.candidate.competition_a_id, detail.candidate.competition_b_id, {
        survivor_competition_id: survivorId,
        reason: consolidateReason.trim(),
        expected_a_revision: detail.competitions[0].revision,
        expected_b_revision: detail.competitions[1].revision,
        expected_review_revision: detail.candidate.review_revision,
        classification_event_id: classId,
        impact_token: impact.token,
      });
      setMessage("Consolidation recorded. The secondary record is redirected and excluded from public results.");
      await refreshCurrent();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Consolidation failed. No automatic retry was made.");
      if (cause instanceof ReviewApiError && cause.status === 409) await refreshCurrent();
    } finally {
      setBusy(false);
    }
  }

  async function reverse(eventId: string, token: string | null) {
    if (!detail || !reversalReason.trim() || !token) {
      setError("Enter a reason and refresh the reversal impact token before reversing.");
      return;
    }
    if (!window.confirm("Reverse this consolidation? Only the redirect is removed; history and private data remain intact.")) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await reverseDuplicate(apiBaseUrl, eventId, {
        reason: reversalReason.trim(),
        expected_a_revision: detail.competitions[0].revision,
        expected_b_revision: detail.competitions[1].revision,
        expected_review_revision: detail.candidate.review_revision,
        impact_token: token,
      });
      setMessage("Previously consolidated; reversed; re-review required.");
      await refreshCurrent();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Reversal failed. No automatic retry was made.");
      if (cause instanceof ReviewApiError && cause.status === 409) await refreshCurrent();
    } finally {
      setBusy(false);
    }
  }

  const canClassify = Boolean(
    detail
    && detail.assessment.assessment_complete
    && !detail.candidate.active_consolidation_event_id
    && detail.competitions[0].duplicate_of_id === null
    && detail.competitions[1].duplicate_of_id === null,
  );
  const canConsolidate = Boolean(
    detail
    && detail.candidate.lifecycle_status === "classified_same"
    && detail.candidate.classification_valid
    && !detail.candidate.active_consolidation_event_id
    && Object.keys(detail.consolidation_impacts).length > 0,
  );
  const selectedImpact = detail && typeof survivorId === "number"
    ? detail.consolidation_impacts[String(survivorId)]
    : undefined;

  return <section className="page-shell state-panel" aria-labelledby="duplicate-review-heading">
    <h2 id="duplicate-review-heading">Potential duplicates</h2>
    <p>Similarity signals help prioritize review; they do not establish that opportunities are the same.</p>
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {items === null ? <p role="status">Loading duplicate queue…</p> : items.length === 0
      ? <p>No duplicate candidates require review.</p>
      : <ul className="admin-queue">{items.map((item) => <li key={`${item.competition_a_id}:${item.competition_b_id}`}>
        <div><h3>{renderQueueTitle(item.title_a, item.title_a_redacted, item.title_a_reason, item.competition_a_id)} / {renderQueueTitle(item.title_b, item.title_b_redacted, item.title_b_reason, item.competition_b_id)}</h3>
          <p>State {item.review_state} · review v{item.review_revision} · score {item.score} · revisions {item.revision_a} / {item.revision_b}</p></div>
        <button type="button" disabled={busy} onClick={() => void open(item)}>Compare records</button>
      </li>)}</ul>}
    <nav aria-label="Duplicate queue pages">
      <button type="button" disabled={busy || offset === 0} onClick={() => setOffset((value) => Math.max(0, value - 50))}>Previous</button>
      <button type="button" disabled={busy || !hasMore} onClick={() => setOffset((value) => value + 50)}>Next</button>
      <button type="button" disabled={busy} onClick={() => { setItems(null); setReload((value) => value + 1); }}>Reload queue</button>
    </nav>
    {busy && <p role="status">Saving or loading duplicate review…</p>}
    {detail && <article aria-label="Duplicate comparison">
      <h3>Candidate details</h3>
      <p>
        Lifecycle: <strong>{detail.candidate.lifecycle_status}</strong>
        {" · "}Summary: {detail.candidate.review_state}
        {" · "}Review v{detail.candidate.review_revision}
        {" · "}Algorithm: {detail.candidate.algorithm_version}
      </p>
      {detail.candidate.stale_reasons.length > 0 && (
        <p role="status">Assessment status: {detail.candidate.stale_reasons.join(", ")}</p>
      )}
      {!detail.assessment.assessment_complete && (
        <p role="alert">Assessment incomplete: {detail.assessment.incomplete_reasons.join(", ")}</p>
      )}
      <h4>Detection signals (authorization-filtered)</h4>
      {detail.candidate.matching_signals.redacted === true
        ? <p>Signals redacted ({String(detail.candidate.matching_signals.reason ?? "restricted")}).</p>
        : <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{JSON.stringify(detail.candidate.matching_signals, null, 2)}</pre>}
      <div className="duplicate-comparison" style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 28rem), 1fr))", gap: "1rem" }}>
        {detail.competitions.map((competition) => <section className="state-panel" key={competition.id}>
          <h3>{renderField(competition.fields.title)}</h3>
          <p>Record {competition.id} · revision {competition.revision} · assessment v{competition.assessment_revision} · {competition.publication_state}
            {competition.duplicate_of_id ? ` · redirects to ${competition.duplicate_of_id}` : ""}</p>
          <dl>
            <dt>Organizers</dt>
            <dd>{competition.organizers.length === 0 ? "Not recorded" : competition.organizers.map((org) => org.authorized && org.name ? org.name : `Restricted (#${org.organizer_id}: ${org.reason ?? "unknown"})`).join(", ")}</dd>
            <dt>Deadline</dt><dd>{renderField(competition.fields.registration_deadline_on)} / {renderField(competition.fields.registration_deadline_at)}</dd>
            <dt>Event start</dt><dd>{renderField(competition.fields.event_starts_on)} / {renderField(competition.fields.event_starts_at)}</dd>
            <dt>Event end</dt><dd>{renderField(competition.fields.event_ends_on)} / {renderField(competition.fields.event_ends_at)}</dd>
            <dt>Official URL</dt><dd>{renderField(competition.fields.official_url)}</dd>
            <dt>Registration URL</dt><dd>{renderField(competition.fields.registration_url)}</dd>
          </dl>
          <h4>Sources and evidence</h4>
          {competition.sources.length === 0 && <p>No source records.</p>}
          {competition.sources.map((source) => <section key={source.id}>
            <h5>{source.publisher ?? source.source_kind} · {source.check_status}</h5>
            {source.source_url_redacted
              ? <p>Source URL restricted</p>
              : source.source_url && (safeSourceUrl(source.source_url)
                ? <a href={safeSourceUrl(source.source_url)} target="_blank" rel="noopener noreferrer">Open source record</a>
                : <p>Source URL unavailable or unsafe</p>)}
            {source.evidence.map((evidence) => <details key={evidence.id}>
              <summary>{evidence.field_name}{evidence.field_key ? ` (${evidence.field_key})` : ""} · {evidence.review_state}{evidence.redacted ? " · restricted" : ""}</summary>
              {evidence.redacted
                ? <p>Value and excerpt withheld ({evidence.authorization_reason}).</p>
                : <>
                    <p>{JSON.stringify(evidence.observed_value)}</p>
                    <p>{evidence.excerpt ?? "No excerpt"} · observed {evidence.observed_at ? new Date(evidence.observed_at).toLocaleString() : "unknown"} · confidence {evidence.confidence ?? "not supplied"}</p>
                  </>}
            </details>)}
          </section>)}
        </section>)}
      </div>

      <fieldset disabled={busy}>
        <legend>Step 1: Classify (no redirect)</legend>
        <label>Classification reason (required)
          <textarea value={classifyReason} maxLength={2000} onChange={(event) => setClassifyReason(event.target.value)} />
        </label>
        <button type="button" disabled={!canClassify || !classifyReason.trim()} onClick={() => void classify("classified_same")}>Classify same occurrence</button>
        <button type="button" disabled={!canClassify || !classifyReason.trim()} onClick={() => void classify("classified_distinct")}>Classify distinct occurrences</button>
      </fieldset>

      {canConsolidate && <fieldset disabled={busy}>
        <legend>Step 2: Consolidate (separate redirect confirmation)</legend>
        <label>Consolidation reason (required)
          <textarea value={consolidateReason} maxLength={2000} onChange={(event) => setConsolidateReason(event.target.value)} />
        </label>
        <label>Canonical survivor (not preselected)
          <select value={survivorId} onChange={(event) => setSurvivorId(event.target.value ? Number(event.target.value) : "")}>
            <option value="">Select a competition</option>
            {detail.competitions.map((competition) => <option key={competition.id} value={competition.id}>
              {renderField(competition.fields.title)} (#{competition.id})
            </option>)}
          </select>
        </label>
        {selectedImpact && (
          <p role="status">
            Impact: {selectedImpact.overlapping_pairs_count} overlapping pair(s)
            {!selectedImpact.publication_safe ? " · publication safety conflict (cannot consolidate)" : ""}
            {!selectedImpact.complete ? " · incomplete impact set" : ""}
          </p>
        )}
        <button
          type="button"
          disabled={
            !consolidateReason.trim()
            || typeof survivorId !== "number"
            || !selectedImpact
            || !selectedImpact.publication_safe
            || !selectedImpact.complete
          }
          onClick={() => void consolidate()}
        >
          Confirm consolidation redirect
        </button>
      </fieldset>}

      {detail.history.length > 0 && <section aria-label="Duplicate decision history">
        <h4>Decision history</h4>
        {detail.history.some((entry) => entry.can_reverse && entry.reversal_impact_token) && (
          <label>Reversal reason (required)
            <textarea value={reversalReason} maxLength={2000} onChange={(event) => setReversalReason(event.target.value)} />
          </label>
        )}
        {detail.history.map((entry) => <article key={entry.id}>
          <p>{entry.created_at} · {entry.action} · v{entry.pair_review_revision ?? "legacy"} · administrator {entry.administrator_id}</p>
          <p>{entry.reason} · resulting revisions {entry.resulting_a_revision}/{entry.resulting_b_revision}</p>
          {entry.can_reverse && entry.reversal_impact_token && (
            <button type="button" disabled={busy || !reversalReason.trim()} onClick={() => void reverse(entry.id, entry.reversal_impact_token)}>
              Reverse consolidation
            </button>
          )}
        </article>)}
      </section>}
    </article>}
  </section>;
}
