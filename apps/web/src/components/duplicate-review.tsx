"use client";

import { useEffect, useState } from "react";

import {
  decideDuplicate,
  duplicateApi,
  DuplicateDetail,
  DuplicateQueueItem,
  confirmDuplicateAction,
  listDuplicateCandidates,
  ReviewApiError,
  reverseDuplicate,
  safeSourceUrl,
} from "@/lib/discovery-review";

function dateLabel(value: string | null, time: string | null) {
  return value ?? (time ? new Date(time).toLocaleString() : "Not provided");
}

export function DuplicateReview({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [items, setItems] = useState<DuplicateQueueItem[] | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [offset, setOffset] = useState(0);
  const [detail, setDetail] = useState<DuplicateDetail | null>(null);
  const [canonicalId, setCanonicalId] = useState<number | "">("");
  const [reason, setReason] = useState("");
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
    setCanonicalId("");
    setReason("");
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
    setDetail(null);
    try {
      setDetail(await duplicateApi<DuplicateDetail>(apiBaseUrl, `/${aId}/${bId}`));
      setReload((value) => value + 1);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not refresh duplicate records.");
    }
  }

  async function decide(action: "confirmed_same" | "confirmed_distinct") {
    if (!detail || !reason.trim()) return;
    const canonical = detail.competitions.find((item) => item.id === canonicalId);
    if (!confirmDuplicateAction(
      action,
      typeof canonicalId === "number" ? canonical?.title ?? `Competition ${canonicalId}` : null,
      reason,
      window.confirm.bind(window),
    )) {
      if (action === "confirmed_same" && typeof canonicalId !== "number") {
        setError("Select the canonical competition before confirming these records are the same.");
      }
      return;
    }
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await decideDuplicate(apiBaseUrl, detail.candidate.competition_a_id, detail.candidate.competition_b_id, {
        action,
        reason: reason.trim(),
        expected_a_revision: detail.competitions[0].revision,
        expected_b_revision: detail.competitions[1].revision,
        ...(action === "confirmed_same" ? { canonical_competition_id: canonicalId as number } : {}),
      });
      setMessage(action === "confirmed_same"
        ? "Duplicate confirmed. The secondary record is redirected and excluded from public results."
        : "Distinct decision recorded.");
      await refreshCurrent();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Decision failed. No automatic retry was made.");
      if (cause instanceof ReviewApiError && cause.status === 409) await refreshCurrent();
    } finally {
      setBusy(false);
    }
  }

  async function reverse(eventId: string) {
    if (!detail || !reason.trim()) {
      setError("Enter a reason before reversing a consolidation.");
      return;
    }
    if (!window.confirm("Reverse this consolidation? The operation is allowed only if neither competition has changed since consolidation.")) return;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await reverseDuplicate(apiBaseUrl, eventId, {
        reason: reason.trim(),
        expected_a_revision: detail.competitions[0].revision,
        expected_b_revision: detail.competitions[1].revision,
      });
      setMessage("Consolidation reversal recorded. Public visibility is restored subject to each record’s publication state.");
      await refreshCurrent();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Reversal failed. No automatic retry was made.");
      if (cause instanceof ReviewApiError && cause.status === 409) await refreshCurrent();
    } finally {
      setBusy(false);
    }
  }

  return <section className="page-shell state-panel" aria-labelledby="duplicate-review-heading">
    <h2 id="duplicate-review-heading">Potential duplicates</h2>
    <p>Similarity signals help prioritize review; they do not establish that opportunities are the same.</p>
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {items === null ? <p role="status">Loading duplicate queue…</p> : items.length === 0
      ? <p>No pending duplicate candidates.</p>
      : <ul className="admin-queue">{items.map((item) => <li key={`${item.competition_a_id}:${item.competition_b_id}`}>
        <div><h3>{item.title_a ?? `Competition ${item.competition_a_id}`} / {item.title_b ?? `Competition ${item.competition_b_id}`}</h3>
          <p>Match score {item.score} · revisions {item.revision_a} / {item.revision_b}</p></div>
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
      <p>Match score: {detail.candidate.score} · Algorithm: {detail.candidate.algorithm_version} · State: {detail.candidate.review_state}</p>
      <h4>Matching signals</h4><pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{JSON.stringify(detail.candidate.matching_signals, null, 2)}</pre>
      <div className="duplicate-comparison" style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 28rem), 1fr))", gap: "1rem" }}>
        {detail.competitions.map((competition) => <section className="state-panel" key={competition.id}>
          <h3>{competition.title ?? `Competition ${competition.id}`}</h3>
          <p>Record {competition.id} · revision {competition.revision} · {competition.publication_state}
            {competition.duplicate_of_id ? ` · redirects to ${competition.duplicate_of_id}` : ""}</p>
          <dl>
            <dt>Organizers</dt><dd>{competition.organizers.join(", ") || "Not recorded"}</dd>
            <dt>Deadline</dt><dd>{dateLabel(competition.registration_deadline_on, competition.registration_deadline_at)}</dd>
            <dt>Event dates</dt><dd>{dateLabel(competition.event_starts_on, competition.event_starts_at)} – {dateLabel(competition.event_ends_on, competition.event_ends_at)}</dd>
            <dt>Official URL</dt><dd>{competition.official_url ?? "Not recorded"}</dd>
            <dt>Registration URL</dt><dd>{competition.registration_url ?? "Not recorded"}</dd>
          </dl>
          <h4>Sources and evidence</h4>
          {competition.sources.length === 0 && <p>No source records.</p>}
          {competition.sources.map((source) => <section key={source.id}>
            <h5>{source.publisher ?? source.source_kind} · {source.check_status}</h5>
            {source.source_url && (safeSourceUrl(source.source_url)
              ? <a href={safeSourceUrl(source.source_url)} target="_blank" rel="noopener noreferrer">Open source record</a>
              : <p>Source URL unavailable or unsafe</p>)}
            {source.evidence.map((evidence) => <details key={evidence.id}>
              <summary>{evidence.field_name}{evidence.field_key ? ` (${evidence.field_key})` : ""} · {evidence.review_state}</summary>
              <p>{JSON.stringify(evidence.observed_value)}</p>
              <p>{evidence.excerpt ?? "No excerpt"} · observed {new Date(evidence.observed_at).toLocaleString()} · confidence {evidence.confidence ?? "not supplied"}</p>
            </details>)}
          </section>)}
        </section>)}
      </div>
      {detail.candidate.review_state === "pending" && <fieldset disabled={busy}>
        <legend>Record decision</legend>
        <label>Canonical survivor (required to confirm same)
          <select value={canonicalId} onChange={(event) => setCanonicalId(event.target.value ? Number(event.target.value) : "")}>
            <option value="">Select a competition</option>
            {detail.competitions.map((competition) => <option key={competition.id} value={competition.id}>{competition.title ?? `Competition ${competition.id}`} (#{competition.id})</option>)}
          </select>
        </label>
        <label>Decision reason (required)
          <textarea value={reason} maxLength={2000} onChange={(event) => setReason(event.target.value)} />
        </label>
        <button type="button" disabled={!reason.trim() || canonicalId === ""} onClick={() => void decide("confirmed_same")}>Confirm same and consolidate</button>
        <button type="button" disabled={!reason.trim()} onClick={() => void decide("confirmed_distinct")}>Confirm distinct</button>
      </fieldset>}
      {detail.history.length > 0 && <section aria-label="Duplicate decision history">
        <h4>Decision history</h4>
        {detail.history.map((entry) => <article key={entry.id}>
          <p>{entry.created_at} · {entry.action} · administrator {entry.administrator_id}</p>
          <p>{entry.reason} · resulting revisions {entry.resulting_a_revision}/{entry.resulting_b_revision}</p>
          {entry.can_reverse && <button type="button" disabled={busy || !reason.trim()} onClick={() => void reverse(entry.id)}>Reverse consolidation</button>}
        </article>)}
      </section>}
    </article>}
  </section>;
}
