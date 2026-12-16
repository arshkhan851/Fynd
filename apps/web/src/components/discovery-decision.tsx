"use client";
import { useEffect, useState } from "react";
import { Detail, reviewApi, ReviewHistory } from "@/lib/discovery-review";

export function DiscoveryDecision({ base, detail, refresh }: { base: string; detail: Detail; refresh: () => void }) {
  const [history, setHistory] = useState<ReviewHistory | null>(null);
  const [reason, setReason] = useState("");
  const [field, setField] = useState("title");
  const [value, setValue] = useState("");
  const [clear, setClear] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const c = detail.competition;
  useEffect(() => {
    let active = true;
    reviewApi<ReviewHistory>(base, `/competitions/${c.id}/history`).then(h => { if (active) setHistory(h); }).catch(() => { if (active) setError("Audit history could not be loaded. Reopen this record."); });
    return () => { active = false; };
  }, [base, c.id, c.revision]);
  async function submit(action: "correct" | "approve" | "reject") {
    if (!reason.trim() || !window.confirm(`${action} this discovery candidate at revision ${c.revision}? This does not publish it or grant organizer consent.`)) return;
    setBusy(true); setError("");
    const date = ["registration_deadline", "event_starts", "event_ends"].includes(field);
    try {
      await reviewApi(base, `/competitions/${c.id}/decision`, { action, expected_revision: c.revision, reason,
        ...(action === "correct" ? { changes: { fields: [clear ? { op: "clear", field } : { op: "set", field, value: date ? { on: value } : value }] } } : {}) });
      refresh();
    } catch (e) { setError(e instanceof Error ? e.message : "Decision failed"); }
    finally { setBusy(false); }
  }
  const last = history?.changes.filter(e => e.action === "review" && e.status === "applied").sort((a,b) => (b.after_revision ?? 0) - (a.after_revision ?? 0))[0];
  const decided = last?.after_revision === c.revision;
  return <section className="state-panel"><h3>Administrative review</h3>
    <p>Discovery decision: {decided ? last?.decision === "approve" ? "Approved for discovery review; not published" : "Rejected" : "Needs review at this revision"}</p>
    <p>Publication and organizer consent are separate. Corrections retain prior evidence as superseded and record an administrator-authored value.</p>
    {error && <p role="alert">{error} <button onClick={refresh}>Reload current record</button></p>}
    {c.publication_state === "unpublished" && <fieldset disabled={busy || !history}><legend>Decision and correction</legend>
      <label>Reason (required)<textarea maxLength={2000} value={reason} onChange={e => setReason(e.target.value)} /></label>
      <button disabled={!reason.trim() || decided} onClick={() => void submit("approve")}>Approve discovery candidate</button>
      <button disabled={!reason.trim() || decided} onClick={() => void submit("reject")}>Reject discovery candidate</button>
      <label>Field<select value={field} onChange={e => { setField(e.target.value); setClear(false); setValue(""); }}>{["title", "description", "eligibility_summary", "official_url", "registration_url", "registration_deadline", "event_starts", "event_ends", "event_timezone", "format"].map(f => <option key={f}>{f}</option>)}</select></label>
      <p>Current: {String(c[field] ?? c[`${field}_on`] ?? c[`${field}_at`] ?? "Missing")}</p>
      <label>New value (dates: YYYY-MM-DD; format: online/offline/hybrid)<textarea disabled={clear} value={value} maxLength={10000} onChange={e => setValue(e.target.value)} /></label>
      {["eligibility_summary", "event_timezone"].includes(field) && <label><input type="checkbox" checked={clear} onChange={e => setClear(e.target.checked)} />Explicitly clear this field</label>}
      <button disabled={!reason.trim() || (!clear && !value.trim())} onClick={() => void submit("correct")}>Apply correction</button>
    </fieldset>}
    <h3>Audit history</h3>{!history ? <p>Loading history…</p> : <>
      {history.changes.length === 0 && history.evidence.length === 0 && <p>No recorded decisions.</p>}
      {history.changes.map(e => <details key={e.id}><summary>{e.timestamp} · {e.action} {e.decision} · {e.status}</summary><p>Actor: {e.actor}</p><p>{e.reason}</p><pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{JSON.stringify({ before: e.before, after: e.after }, null, 2)}</pre></details>)}
      {history.evidence.map(e => <p key={e.id}>{e.timestamp} · {e.field}: {e.previous} → {e.resulting} · Actor {e.actor}</p>)}
    </>}
  </section>;
}
