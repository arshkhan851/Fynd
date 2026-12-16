export type QueueItem = { id: number; title: string | null; revision: number; publication_state: string };
export type Evidence = { id: number; field_name: string; observed_value: Record<string, unknown>; evidence_excerpt: string | null; observed_at: string; review_state: string; confidence: string | number | null };
export type ReviewHistory = { changes: { id: string; actor: string; timestamp: string; status: string; action: string; decision: string | null; reason: string; before: unknown; after: unknown; after_revision: number | null }[]; evidence: { id: string; actor: string; timestamp: string; action: string; field: string; previous: string; resulting: string }[] };
export function classifyEvidence(item: Evidence, peers: Evidence[], now: number): string {
  if (["rejected", "superseded"].includes(item.review_state)) return item.review_state;
  const observed = Date.parse(item.observed_at);
  if (!Number.isFinite(observed) || observed > now) return "Unverified timestamp";
  if (now - observed > 30 * 86400000) return "Stale observation (over 30 days)";
  const values = peers.filter(e => e.field_name === item.field_name && ["candidate", "selected"].includes(e.review_state));
  if (values.some(e => JSON.stringify(e.observed_value) !== JSON.stringify(item.observed_value))) return "Conflicting observations";
  return item.review_state === "selected" ? "Accepted; independently unverified" : "Unverified observation";
}
export type Detail = { competition: QueueItem & Record<string, unknown>; sources: { id: number; source_url: string; publisher: string | null; registry_source_id: string | null; check_status: string; evidence: Evidence[] }[] };
export class ReviewApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}
export async function reviewApi<T>(base: string, path: string, body?: unknown): Promise<T> {
  if (!base) throw new Error("API configuration is unavailable.");
  const response = await fetch(new URL(`/api/v1/admin/evidence${path}`, base), {
    method: body === undefined ? "GET" : "POST", credentials: "include", cache: "no-store",
    ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  if (!response.ok) throw new ReviewApiError(response.status,
    response.status === 409 ? "This record changed. Review the refreshed information before deciding again." :
    response.status === 401 ? "Please sign in again." : response.status === 403 ? "Administrator access or source review permission is required." :
    response.status === 422 ? "This evidence cannot be applied. Its value or field is unsupported." : "Review could not be completed. Reload before retrying.");
  return response.json() as Promise<T>;
}
export async function decideEvidence(base: string, id: number, action: "accept" | "reject", revision: number) {
  return reviewApi(base, `/${id}/${action}`, action === "accept" ? { expected_revision: revision } : {});
}
export function safeSourceUrl(value: string): string | undefined {
  try { const url = new URL(value); return ["http:", "https:"].includes(url.protocol) && !url.username && !url.password ? url.href : undefined; } catch { return undefined; }
}

export type DuplicateQueueItem = {
  competition_a_id: number;
  competition_b_id: number;
  title_a: string | null;
  title_b: string | null;
  score: number | string;
  review_state: string;
  revision_a: number;
  revision_b: number;
};
export type DuplicateEvidence = {
  id: number;
  field_name: string;
  field_key: string;
  observed_value: Record<string, unknown>;
  excerpt: string | null;
  observed_at: string;
  review_state: string;
  confidence: number | string | null;
};
export type DuplicateCompetition = {
  id: number;
  title: string | null;
  revision: number;
  publication_state: string;
  duplicate_of_id: number | null;
  official_url: string | null;
  registration_url: string | null;
  registration_deadline_on: string | null;
  registration_deadline_at: string | null;
  event_starts_on: string | null;
  event_starts_at: string | null;
  event_ends_on: string | null;
  event_ends_at: string | null;
  organizers: string[];
  sources: {
    id: number;
    source_kind: string;
    source_url: string | null;
    publisher: string | null;
    registry_source_id: string | null;
    check_status: string;
    evidence: DuplicateEvidence[];
  }[];
};
export type DuplicateDetail = {
  candidate: {
    competition_a_id: number;
    competition_b_id: number;
    score: number | string;
    matching_signals: Record<string, unknown>;
    algorithm_version: string;
    review_state: string;
    created_at: string;
  };
  competitions: [DuplicateCompetition, DuplicateCompetition];
  history: {
    id: string;
    administrator_id: string;
    action: string;
    reason: string;
    created_at: string;
    resulting_a_revision: number;
    resulting_b_revision: number;
    can_reverse: boolean;
  }[];
};

export async function duplicateApi<T>(base: string, path: string, body?: unknown): Promise<T> {
  if (!base) throw new Error("API configuration is unavailable.");
  const response = await fetch(new URL(`/api/v1/admin/duplicates${path}`, base), {
    method: body === undefined ? "GET" : "POST",
    credentials: "include",
    cache: "no-store",
    ...(body === undefined
      ? {}
      : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  if (!response.ok) {
    let detail = "Duplicate review failed. Reload and review the current records.";
    try {
      const payload = await response.json() as { detail?: string };
      if (typeof payload.detail === "string") detail = payload.detail;
    } catch { /* Use the safe fallback for non-JSON responses. */ }
    if (response.status === 401) detail = "Please sign in again to review duplicates.";
    if (response.status === 403) detail = "Administrator access is required for duplicate review.";
    if (response.status === 409) detail = "These records changed. Current data was refreshed; review it before deciding again.";
    throw new ReviewApiError(response.status, detail);
  }
  return response.json() as Promise<T>;
}

export function listDuplicateCandidates(base: string, offset = 0) {
  return duplicateApi<{ items: DuplicateQueueItem[]; has_more: boolean }>(base, `?limit=50&offset=${offset}`);
}

export function decideDuplicate(
  base: string,
  aId: number,
  bId: number,
  input: {
    action: "confirmed_same" | "confirmed_distinct";
    reason: string;
    expected_a_revision: number;
    expected_b_revision: number;
    canonical_competition_id?: number;
  },
) {
  return duplicateApi<{ status: string; event_id: string; action: string }>(
    base,
    `/${aId}/${bId}/decision`,
    input,
  );
}

export function reverseDuplicate(base: string, eventId: string, input: {
  reason: string;
  expected_a_revision: number;
  expected_b_revision: number;
}) {
  return duplicateApi<{ status: string; event_id: string; action: string }>(
    base,
    `/events/${encodeURIComponent(eventId)}/reverse`,
    input,
  );
}

export function confirmDuplicateAction(
  action: "confirmed_same" | "confirmed_distinct",
  canonicalLabel: string | null,
  reason: string,
  confirm: (message: string) => boolean,
) {
  if (!reason.trim() || (action === "confirmed_same" && !canonicalLabel)) return false;
  const prompt = action === "confirmed_same"
    ? `Keep “${canonicalLabel}” as the canonical survivor and redirect the other record? Both revisions are checked.`
    : "Confirm these are distinct opportunities? This decision is recorded.";
  return confirm(prompt);
}
