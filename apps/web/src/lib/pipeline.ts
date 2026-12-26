export const PIPELINE_STATUSES = [
  "considering",
  "preparing",
  "registered",
  "participating",
  "completed",
  "not_pursuing",
] as const;

export type PipelineStatus = (typeof PIPELINE_STATUSES)[number];

export type CompetitionSummary = {
  id: number;
  title: string;
  registration_deadline_on: string | null;
  registration_deadline_at: string | null;
  event_starts_on: string | null;
  event_starts_at: string | null;
  event_ends_on: string | null;
  event_ends_at: string | null;
  organizer_names: string[];
};

export type PipelineEntry = {
  id: string;
  competition_id: number | null;
  status: PipelineStatus;
  revision: number;
  note: string | null;
  archived_at: string | null;
  created_at: string;
  updated_at: string;
  competition: CompetitionSummary | null;
};

export type PipelinePage = {
  items: PipelineEntry[];
  total: number;
  limit: number;
  offset: number;
};

export type PipelineEvent = {
  id: string;
  revision: number;
  changes: Record<string, unknown>;
  created_at: string;
};

export type PipelineHistory = {
  items: PipelineEvent[];
  limit: number;
  offset: number;
};

export class PipelineApiError extends Error {
  constructor(
    public readonly status: number | null,
    message: string,
  ) {
    super(message);
    this.name = "PipelineApiError";
  }
}

/** Invalidates responses from an older page or authentication session. */
export class PipelineRequestGate {
  private generation = 0;

  begin(): number {
    this.generation += 1;
    return this.generation;
  }

  invalidate(): void {
    this.generation += 1;
  }

  isCurrent(generation: number): boolean {
    return generation === this.generation;
  }
}

const ROOT = "/api/v1/me/pipeline";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isStatus(value: unknown): value is PipelineStatus {
  return typeof value === "string" && PIPELINE_STATUSES.includes(value as PipelineStatus);
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function isSummary(value: unknown): value is CompetitionSummary | null {
  if (value === null) return true;
  return (
    isRecord(value) &&
    Number.isSafeInteger(value.id) &&
    (value.id as number) > 0 &&
    typeof value.title === "string" &&
    [
      "registration_deadline_on",
      "registration_deadline_at",
      "event_starts_on",
      "event_starts_at",
      "event_ends_on",
      "event_ends_at",
    ].every((key) => isNullableString(value[key]))
    && Array.isArray(value.organizer_names)
    && value.organizer_names.every((name) => typeof name === "string")
  );
}

function isEntry(value: unknown): value is PipelineEntry {
  return (
    isRecord(value) &&
    typeof value.id === "string" &&
    (value.competition_id === null || Number.isSafeInteger(value.competition_id)) &&
    isStatus(value.status) &&
    Number.isSafeInteger(value.revision) &&
    (value.note === null || typeof value.note === "string") &&
    (value.archived_at === null || typeof value.archived_at === "string") &&
    typeof value.created_at === "string" &&
    typeof value.updated_at === "string" &&
    isSummary(value.competition)
  );
}

function isPage(value: unknown): value is PipelinePage {
  return (
    isRecord(value) &&
    Array.isArray(value.items) &&
    value.items.every(isEntry) &&
    Number.isSafeInteger(value.total) &&
    Number.isSafeInteger(value.limit) &&
    Number.isSafeInteger(value.offset)
  );
}

async function request<T>(
  base: string,
  path: string,
  validate: (value: unknown) => value is T,
  init?: RequestInit,
): Promise<T> {
  if (!base) throw new PipelineApiError(null, "API_BASE_URL is not set.");

  let response: Response;
  try {
    response = await fetch(new URL(`${ROOT}${path}`, base), {
      ...init,
      cache: "no-store",
      credentials: "include",
    });
  } catch {
    throw new PipelineApiError(null, "Could not reach the API. Check your connection and retry.");
  }

  if (!response.ok) {
    const messages: Record<number, string> = {
      401: "Sign in to view your Pipeline.",
      404: "Pipeline entry not found.",
      409: "This Pipeline entry changed. Refresh it before trying again.",
      422: "The Pipeline request was not valid.",
    };
    throw new PipelineApiError(
      response.status,
      messages[response.status] ?? `Pipeline request failed (HTTP ${response.status}).`,
    );
  }

  const body: unknown = await response.json().catch(() => null);
  if (!validate(body)) throw new PipelineApiError(response.status, "Unexpected response from the API.");
  return body;
}

export function listPipeline(
  base: string,
  options: { limit?: number; offset?: number; status?: PipelineStatus; signal?: AbortSignal } = {},
): Promise<PipelinePage> {
  const query = new URLSearchParams({
    limit: String(options.limit ?? 20),
    offset: String(options.offset ?? 0),
    archived: "false",
  });
  if (options.status) query.set("status", options.status);
  return request(base, `?${query}`, isPage, { signal: options.signal });
}

export function getPipelineEntry(base: string, id: string): Promise<PipelineEntry> {
  return request(base, `/${encodeURIComponent(id)}`, isEntry);
}

export function createPipelineEntry(
  base: string,
  competitionId: number,
  status: PipelineStatus = "considering",
): Promise<PipelineEntry> {
  return request(base, "", isEntry, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ competition_id: competitionId, status }),
  });
}

export function updatePipelineEntry(
  base: string,
  id: string,
  update: { expected_revision: number; status?: PipelineStatus; note?: string | null; archived?: boolean },
): Promise<PipelineEntry> {
  return request(base, `/${encodeURIComponent(id)}`, isEntry, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(update),
  });
}

export function getPipelineHistory(
  base: string,
  id: string,
  limit = 20,
  offset = 0,
): Promise<PipelineHistory> {
  return request(
    base,
    `/${encodeURIComponent(id)}/history?${new URLSearchParams({ limit: String(limit), offset: String(offset) })}`,
    (value): value is PipelineHistory =>
      isRecord(value) &&
      Array.isArray(value.items) &&
      Number.isSafeInteger(value.limit) &&
      Number.isSafeInteger(value.offset),
  );
}

export function deletePipelineEntry(base: string, id: string, revision: number): Promise<void> {
  if (!base) return Promise.reject(new PipelineApiError(null, "API_BASE_URL is not set."));
  return fetch(new URL(`${ROOT}/${encodeURIComponent(id)}?expected_revision=${revision}`, base), {
    method: "DELETE",
    cache: "no-store",
    credentials: "include",
  })
    .then((response) => {
      if (!response.ok) {
        throw new PipelineApiError(
          response.status,
          response.status === 409
            ? "This Pipeline entry changed. Refresh it before trying again."
            : `Pipeline request failed (HTTP ${response.status}).`,
        );
      }
    })
    .catch((error: unknown) => {
      if (error instanceof PipelineApiError) throw error;
      throw new PipelineApiError(null, "Could not reach the API. Check your connection and retry.");
    });
}
