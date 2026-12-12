export type ChangeField = { op: "set" | "clear"; field: string; value?: string | { on: string } | { at: string } };
export type Changes = { fields?: ChangeField[]; categories?: { ids: number[]; primary_id: number | null } };
export type ManagedCompetition = { id: number; revision: number; values: Record<string, unknown> };
export type ChangeRecord = {
  id: string; competition_id: number; action: string; status: string; base_revision: number;
  current_revision: number; stale: boolean; base_values: Record<string, unknown>;
  current_values: Record<string, unknown>; changes: Changes; reason: string;
  events: { status: string; reason: string; created_at: string; after_revision: number | null }[];
};

export class ChangeApiError extends Error {
  constructor(public readonly status: number, message: string) { super(message); }
}

export async function changeApi<T>(base: string, path: string, body?: unknown): Promise<T> {
  if (!base) throw new Error("The API is not configured. Please try again later.");
  const response = await fetch(new URL(`/api/v1${path}`, base), {
    method: body === undefined ? "GET" : "POST", credentials: "include", cache: "no-store",
    ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  if (response.status === 401) throw new ChangeApiError(401, "Please sign in again to manage listing changes. Your session may have expired.");
  if (response.status === 403) throw new ChangeApiError(403, "You do not have permission to access these listing changes.");
  if (response.status === 404) throw new Error("This listing or request is no longer available.");
  const data = await response.json().catch(() => ({ detail: "The API returned an unreadable response. Please reload." }));
  if (!response.ok) throw new Error(response.status === 409
    ? `Conflict: ${data.detail}. Reload to review current information; changes were not automatically rebased.`
    : typeof data.detail === "string" ? data.detail : "Request could not be completed. Check the fields and your access.");
  return data as T;
}

export function proposedValue(record: ChangeRecord, field: string): unknown {
  const change = record.changes.fields?.find((item) => item.field === field);
  return change?.op === "clear" ? "Explicitly cleared" : change?.value;
}
