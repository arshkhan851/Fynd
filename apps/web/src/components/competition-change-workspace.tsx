"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { changeApi, ChangeApiError, ChangeRecord, Changes, ManagedCompetition } from "@/lib/competition-changes";
import { AUTH_LOGOUT_EVENT, getCurrentUser } from "@/lib/submissions";
import { getCompetitionCategories, type CompetitionCategoryOption } from "@/lib/competitions";
import { CURRENT_CONSENT_DECLARATION_TEXT, CURRENT_CONSENT_DECLARATION_VERSION } from "@/lib/submission-consent";

const fields = ["title", "description", "eligibility_summary", "official_url", "registration_url", "registration_deadline", "event_starts", "event_ends", "event_timezone", "format"];
function label(value: unknown) { return value == null ? "Not provided" : typeof value === "object" ? JSON.stringify(value) : String(value); }
function categoryLabel(value: unknown, options: CompetitionCategoryOption[]) {
  if (!value || typeof value !== "object" || !("ids" in value) || !Array.isArray(value.ids)) return label(value);
  if (!value.ids.length) return "No categories";
  const primary = "primary_id" in value ? value.primary_id : null;
  return value.ids.map(id => `${options.find(c => c.id === id)?.name ?? `Category ${id}`}${id === primary ? " (primary)" : ""}`).join(", ");
}
function eventTime(value: string) {
  const time = new Date(value);
  return Number.isNaN(time.getTime()) ? "Time unavailable" : `${new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" }).format(time)} IST`;
}
export function ChangeComparison({ record, categories = [] }: { record: ChangeRecord; categories?: CompetitionCategoryOption[] }) {
  return <><p>Request revision {record.base_revision}; current revision {record.current_revision}</p>
    {record.stale && <p role="alert">This request is stale. It cannot be approved. Reject or withdraw it and submit a new request after reviewing current values.</p>}
    <div className="change-comparison" tabIndex={0} role="region" aria-label="Before and after comparison"><table><thead><tr><th>Field</th><th>When requested</th><th>Current</th><th>Proposed</th></tr></thead><tbody>
      {(record.changes.fields ?? []).map((change) => <tr key={change.field}><th>{change.field}</th><td>{label(record.base_values[change.field] ?? record.base_values[`${change.field}_on`] ?? record.base_values[`${change.field}_at`])}</td><td>{label(record.current_values[change.field] ?? record.current_values[`${change.field}_on`] ?? record.current_values[`${change.field}_at`])}</td><td>{change.op === "clear" ? "Explicitly cleared" : label(change.value)}</td></tr>)}
      {record.changes.categories && <tr><th>Categories</th><td>{categoryLabel(record.base_values.categories, categories)}</td><td>{categoryLabel(record.current_values.categories, categories)}</td><td>{categoryLabel(record.changes.categories, categories)}</td></tr>}
      <tr><th>Publication</th><td>{label(record.base_values.publication_state)}</td><td>{label(record.current_values.publication_state)}</td><td>{record.action === "correct" ? "Unchanged" : record.action}</td></tr>
    </tbody></table></div>
    <p className="comparison-hint">Scroll the comparison horizontally on narrow screens.</p>
    <h3>Decision history</h3><ol>{record.events.map((event, i) => <li key={i}>{event.status.replaceAll("_", " ")}: {event.reason} — <time dateTime={event.created_at}>{eventTime(event.created_at)}</time>{event.after_revision !== null && ` (revision ${event.after_revision})`}</li>)}</ol></>;
}

export function CompetitionChangeWorkspace({ apiBaseUrl, admin = false }: { apiBaseUrl: string; admin?: boolean }) {
  const [records, setRecords] = useState<ChangeRecord[]>([]);
  const [managed, setManaged] = useState<ManagedCompetition[]>([]);
  const [selected, setSelected] = useState("");
  const [action, setAction] = useState("correct");
  const [reason, setReason] = useState("");
  const [operations, setOperations] = useState<Record<string, { op: string; value: string; precision: string }>>({});
  const [categories, setCategories] = useState("");
  const [primary, setPrimary] = useState("");
  const [replaceCategories, setReplaceCategories] = useState(false);
  const [categoryOptions, setCategoryOptions] = useState<CompetitionCategoryOption[]>([]);
  const [access, setAccess] = useState(false);
  const [consent, setConsent] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [offset, setOffset] = useState(0);
  const lock = useRef(false);
  const generation = useRef(0);
  useEffect(() => {
    let active = true;
    const id = ++generation.current;
    getCurrentUser(apiBaseUrl).then(user => {
      if (!user) throw new Error("Please sign in to manage listing changes.");
      if (admin && !user.is_admin) throw new Error("Administrator access is required.");
      return Promise.all([
      changeApi<ChangeRecord[]>(apiBaseUrl, `${admin ? "/admin/competition-changes" : "/competition-changes/me"}?offset=${offset}`),
      admin ? Promise.resolve([]) : changeApi<ManagedCompetition[]>(apiBaseUrl, `/competition-changes/managed?offset=${offset}`),
      getCompetitionCategories(apiBaseUrl),
    ]); }).then(([requests, competitions, options]) => { if (active && id === generation.current) { setAccess(true); setRecords(requests); setManaged(competitions); setCategoryOptions(options.status === "ok" ? options.data : []); setLoading(false); } })
      .catch((e: unknown) => { if (active && id === generation.current) { setAccess(false); setRecords([]); setManaged([]); setError(e instanceof Error ? e.message : "Could not load requests"); setLoading(false); } });
    const logout = () => { generation.current++; setAccess(false); setRecords([]); setManaged([]); setSelected(""); setSuccess(""); setError("Sign in to manage listing changes."); };
    window.addEventListener(AUTH_LOGOUT_EVENT, logout);
    return () => { active = false; window.removeEventListener(AUTH_LOGOUT_EVENT, logout); };
  }, [apiBaseUrl, admin, refresh, offset]);
  async function perform(path: string, payload: unknown) {
    if (lock.current) return;
    lock.current = true; setBusy(true); setError(""); setSuccess("");
    const id = generation.current;
    try { await changeApi(apiBaseUrl, path, payload); if (id === generation.current) { setSuccess("The server confirmed the request."); setRefresh(x => x + 1); setLoading(true); } }
    catch (e) { if (id === generation.current) { setError(e instanceof Error ? e.message : "Request failed"); if (e instanceof ChangeApiError) { setAccess(false); setRecords([]); setManaged([]); } } }
    finally { lock.current = false; setBusy(false); }
  }
  function submit() {
    const target = managed.find(c => String(c.id) === selected);
    if (!target) { setError("Select a competition."); return; }
    const changes: Changes = {};
    if (action === "correct" || action === "restore") {
      changes.fields = Object.entries(operations).filter(([,v]) => v.op !== "unchanged").map(([field,v]) => v.op === "clear"
        ? { field, op: "clear" } : { field, op: "set", value: ["event_starts", "event_ends", "registration_deadline"].includes(field)
          ? v.precision === "on" ? { on: v.value } : { at: v.value } : v.value });
      if (replaceCategories) changes.categories = { ids: categories.trim() ? categories.split(",").map(v => Number(v.trim())) : [], primary_id: primary ? Number(primary) : null };
      if (!consent) { setError("Accept the permission declaration."); return; }
    }
    void perform(`/competitions/${target.id}/change-requests`, { schema_version: 1, action, base_revision: target.revision, reason, changes,
      ...((action === "correct" || action === "restore") ? { consent: { declaration_version: CURRENT_CONSENT_DECLARATION_VERSION, declaration_text: CURRENT_CONSENT_DECLARATION_TEXT } } : {}) });
  }
  return <main className="page-shell submission-page change-workspace"><h1 className="editorial-heading">{admin ? "Published listing review" : "Manage published listings"}</h1>
    <p>Changes require administrator review. The public listing stays unchanged until approval.</p>
    {error && <p role="alert">{error}</p>}{success && <p role="status">{success}</p>}
    <button disabled={busy} onClick={() => { setError(""); setSelected(""); setOperations({}); setConsent(false); setLoading(true); setRefresh(x => x + 1); }}>Reload current information</button>
    {loading ? <p role="status">Loading…</p> : !access ? <Link href={`/login?next=${encodeURIComponent(admin ? "/admin/changes" : "/submissions/changes")}`}>Sign in</Link> : <>
      {!admin && <form onSubmit={e => { e.preventDefault(); submit(); }}>
        {!managed.length && <p>No managed listings on this page. Only approved submissions you own are available here.</p>}
        <label>Competition<select required value={selected} onChange={e => { setSelected(e.target.value); setOperations({}); setReplaceCategories(false); setCategories(""); setPrimary(""); setConsent(false); }}><option value="">Select a listing</option>{managed.map(c => <option key={c.id} value={c.id}>{label(c.values.title)} — {label(c.values.publication_state)} (revision {c.revision})</option>)}</select></label>
        <label>Action<select value={action} onChange={e => setAction(e.target.value)}>{["correct","cancel","remove","restore"].map(x => <option key={x}>{x}</option>)}</select></label>
        {(action === "correct" || action === "restore") && <fieldset><legend>Proposed changes — omitted fields stay unchanged</legend>{fields.map(field => {
          const value = operations[field] ?? { op: "unchanged", value: "", precision: "on" };
          const update = (patch: Partial<typeof value>) => setOperations(all => ({ ...all, [field]: { ...value, ...patch } }));
          return <div key={field}><label>{field}<select value={value.op} onChange={e => update({ op: e.target.value })}><option value="unchanged">Unchanged</option><option value="set">Set</option>{["eligibility_summary","event_timezone"].includes(field) && <option value="clear">Clear explicitly</option>}</select></label>{value.op === "set" && <><label>New {field}<input required maxLength={10000} value={value.value} onChange={e => update({ value: e.target.value })}/></label>{["event_starts","event_ends","registration_deadline"].includes(field) && <label>Precision<select value={value.precision} onChange={e => update({ precision: e.target.value })}><option value="on">Date only (YYYY-MM-DD)</option><option value="at">Timestamp with timezone offset</option></select></label>}</>}</div>;
        })}<label><input type="checkbox" checked={replaceCategories} onChange={e => setReplaceCategories(e.target.checked)}/>Replace category set</label>{replaceCategories && <fieldset><legend>New category set (select none to clear)</legend>{!categoryOptions.length && <p>No categories available. Reload before changing categories.</p>}{categoryOptions.map(category => <label key={category.id}><input type="checkbox" checked={categories.split(",").includes(String(category.id))} onChange={e => { const ids = categories.split(",").filter(Boolean).filter(id => id !== String(category.id)); if (e.target.checked) ids.push(String(category.id)); setCategories(ids.join(",")); if (!ids.includes(primary)) setPrimary(""); }}/>{category.name}</label>)}<label>Primary category<select value={primary} onChange={e => setPrimary(e.target.value)}><option value="">None</option>{categoryOptions.filter(c => categories.split(",").includes(String(c.id))).map(c => <option key={c.id} value={c.id}>{c.name}</option>)}</select></label></fieldset>}
        <label><input type="checkbox" checked={consent} onChange={e => setConsent(e.target.checked)}/>{CURRENT_CONSENT_DECLARATION_TEXT}</label></fieldset>}
        <label>Reason<textarea required maxLength={2000} value={reason} onChange={e => setReason(e.target.value)}/></label><button disabled={busy || !selected}>Submit for administrator review</button>
      </form>}
      {!records.length && <p>No requests on this page.</p>}{records.map(record => <section className="state-panel" key={record.id}><h2>Competition {record.competition_id}: {record.action} — {record.status}</h2><p>{record.reason}</p><p>Official source supplied with this listing: {label(record.current_values.official_url)}. Review the proposal against current source information before deciding.</p><ChangeComparison record={record} categories={categoryOptions}/>
        {admin ? <Decision record={record} busy={busy} perform={perform}/> : ["pending","under_review"].includes(record.status) && <button disabled={busy} onClick={() => void perform(`/competition-changes/${record.id}/withdraw`, { expected_revision: record.base_revision, reason: "Withdrawn by requester" })}>Withdraw request</button>}
      </section>)}
      <nav aria-label="Change request pages"><button disabled={busy || offset === 0} onClick={() => { setOffset(Math.max(0,offset-50)); setLoading(true); }}>Previous</button><button disabled={busy || (records.length < 50 && managed.length < 50)} onClick={() => { setOffset(offset+50); setLoading(true); }}>Next</button></nav>
    </>}
  </main>;
}
function Decision({ record, busy, perform }: { record: ChangeRecord; busy: boolean; perform: (path: string, body: unknown) => Promise<void> }) {
  const [reason,setReason] = useState("");
  if (!["pending", "under_review"].includes(record.status)) return null;
  return <div><label>Decision reason<input maxLength={2000} value={reason} onChange={e => setReason(e.target.value)}/></label>{(record.status === "pending" ? ["start-review"] : record.status === "under_review" ? ["approve","reject"] : []).map(action => <button key={action} disabled={busy || !reason.trim() || (action === "approve" && record.stale)} onClick={() => {
    if (action !== "start-review" && !window.confirm(`${action === "approve" ? "Approve" : "Reject"} this ${record.action} request? ${action === "approve" ? "This changes the public listing." : "The public listing will remain unchanged."}`)) return;
    void perform(`/admin/competition-changes/${record.id}/${action}`, { expected_revision: record.base_revision, reason });
  }}>{action}</button>)}</div>;
}
