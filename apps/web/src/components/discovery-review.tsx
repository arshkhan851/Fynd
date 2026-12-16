"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { DiscoveryDecision } from "@/components/discovery-decision";
import { DuplicateReview } from "@/components/duplicate-review";
import { classifyEvidence } from "@/lib/discovery-review";
import { decideEvidence, Detail, QueueItem, reviewApi, ReviewApiError, safeSourceUrl } from "@/lib/discovery-review";

export function DiscoveryReview({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [page, setPage] = useState<{ items: QueueItem[]; has_more: boolean } | null>(null);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [offset, setOffset] = useState(0);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [observedNow] = useState(() => Date.now());
  useEffect(() => {
    let active = true;
    reviewApi<{ items: QueueItem[]; has_more: boolean }>(apiBaseUrl, `/competitions?offset=${offset}`)
      .then(value => { if (active) setPage(value); })
      .catch(error => { if (active) { setPage(null); setDetail(null); setMessage(error.message); } });
    return () => { active = false; };
  }, [apiBaseUrl, offset, reload]);
  async function open(id: number) {
    setBusy(true); setDetail(null); setMessage("");
    try { setDetail(await reviewApi<Detail>(apiBaseUrl, `/competitions/${id}`)); }
    catch (error) { setMessage(error instanceof Error ? error.message : "Could not load opportunity."); }
    finally { setBusy(false); }
  }
  async function decide(id: number, action: "accept" | "reject") {
    if (!detail || !window.confirm(`${action === "accept" ? "Accept this evidence and update the canonical field" : "Reject this evidence"}? This decision is recorded in the audit history.`)) return;
    const cid = detail.competition.id;
    setBusy(true); setMessage("");
    try {
      await decideEvidence(apiBaseUrl, id, action, detail.competition.revision);
      setDetail(await reviewApi<Detail>(apiBaseUrl, `/competitions/${cid}`));
      setMessage("Evidence decision recorded. Publication state is shown below.");
      setReload(v => v + 1);
    } catch (error) {
      setDetail(null);
      if (error instanceof ReviewApiError && error.status === 409) {
        try { setDetail(await reviewApi<Detail>(apiBaseUrl, `/competitions/${cid}`)); }
        catch { /* Keep stale evidence hidden if refresh fails. */ }
      }
      setMessage(error instanceof Error ? error.message : "Decision failed. Reload before retrying.");
    } finally { setBusy(false); }
  }
  return <main className="page-shell submission-page">
    <Link href="/admin">Administration</Link><h1 className="editorial-heading">Discovery review</h1>
    <p>Review source evidence before publication. Accepted evidence updates canonical fields; it does not publish an opportunity.</p>
    <DuplicateReview apiBaseUrl={apiBaseUrl} />
    {message && <p role="status" className="state-panel">{message}</p>}
    <button disabled={busy} onClick={() => { setPage(null); setDetail(null); setMessage(""); setReload(v => v + 1); }}>Reload queue</button>
    {!page && !message && <p role="status">Loading review queue…</p>}
    {page && <><h2>Opportunities with source records</h2><p>Includes pending and previously reviewed records.</p>
      {page.items.length === 0 && <p>No opportunities in this page.</p>}
      <ul className="admin-queue">{page.items.map(item => <li key={item.id}><div><h3>{item.title ?? `Untitled candidate #${item.id}`}</h3><p>{item.publication_state} · Revision {item.revision}</p></div><button disabled={busy} onClick={() => void open(item.id)}>Review opportunity</button></li>)}</ul>
      <nav aria-label="Review queue pages"><button disabled={busy || offset === 0} onClick={() => { setPage(null); setDetail(null); setOffset(v => Math.max(0, v - 25)); }}>Previous</button><button disabled={busy || !page.has_more} onClick={() => { setPage(null); setDetail(null); setOffset(v => v + 25); }}>Next</button></nav></>}
    {busy && <p role="status">Loading or saving review…</p>}
    {detail && <section aria-label="Opportunity review"><h2>{detail.competition.title ?? "Untitled candidate"}</h2><p>Publication: {detail.competition.publication_state} · Revision {detail.competition.revision}</p>
      <h3>Canonical information</h3><dl>{Object.entries(detail.competition).map(([key, value]) => <div key={key}><dt>{key.replaceAll("_", " ")}</dt><dd style={{ overflowWrap: "anywhere" }}>{value === null ? "Missing / unverified" : typeof value === "object" ? JSON.stringify(value) : String(value)}</dd></div>)}</dl>
      <DiscoveryDecision key={`${detail.competition.id}:${detail.competition.revision}`} base={apiBaseUrl} detail={detail} refresh={() => void open(detail.competition.id)} />
      <Link href="/admin/changes">Published listing change requests</Link>
      {detail.sources.map(source => <article className="state-panel" key={source.id}><h3>{source.publisher ?? "Publisher unknown"}</h3><p>Registry: {source.registry_source_id ?? "Unverified identity"} · Source check: {source.check_status}</p>
        {safeSourceUrl(source.source_url) ? <a href={safeSourceUrl(source.source_url)} target="_blank" rel="noopener noreferrer">Open source</a> : <p>Source URL unavailable or unsafe</p>}
        {source.evidence.length === 0 && <p>No field evidence available.</p>}
        {source.evidence.map(e => <section key={e.id}><h4>{e.field_name} — {e.review_state === "selected" ? "Accepted evidence" : e.review_state}</h4><p style={{ overflowWrap: "anywhere" }}>{JSON.stringify(e.observed_value)}</p><blockquote>{e.evidence_excerpt ?? "No excerpt provided"}</blockquote><p>Observed: {e.observed_at} · Confidence: {e.confidence ?? "Not supplied"}</p>
          <p>{classifyEvidence(e, detail.sources.flatMap(s => s.evidence), observedNow)}. Check the source before accepting; acceptance alone is not independent verification.</p>
          {e.review_state === "candidate" && <><button disabled={busy} onClick={() => void decide(e.id, "accept")}>Accept evidence</button><button disabled={busy} onClick={() => void decide(e.id, "reject")}>Reject evidence</button></>}
        </section>)}</article>)}
    </section>}
  </main>;
}
