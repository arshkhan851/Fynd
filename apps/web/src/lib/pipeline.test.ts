import { afterEach, describe, expect, it, vi } from "vitest";

import {
  listPipeline,
  PipelineApiError,
  PIPELINE_STATUSES,
  type PipelineEntry,
} from "./pipeline";

afterEach(() => vi.restoreAllMocks());

const competition = {
  id: 41,
  title: "Campus Design Challenge",
  registration_deadline_on: "2026-12-01",
  registration_deadline_at: null,
  event_starts_on: "2026-12-10",
  event_starts_at: null,
  event_ends_on: "2026-12-12",
  event_ends_at: null,
  organizer_names: ["Student Design Society"],
};

const entry: PipelineEntry = {
  id: "b05dd746-6952-4c05-a20d-6a9ae3dfe392",
  competition_id: 41,
  status: "considering",
  revision: 0,
  note: null,
  archived_at: null,
  created_at: "2026-11-20T10:00:00Z",
  updated_at: "2026-11-20T10:00:00Z",
  competition,
};

describe("Pipeline API client", () => {
  it("loads a page with public summaries and nullable orphan summaries", async () => {
    const page = { items: [entry, { ...entry, id: "orphan", competition_id: null, competition: null }], total: 2, limit: 20, offset: 0 };
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json(page));

    await expect(listPipeline("http://api.test")).resolves.toEqual(page);
    expect(fetch).toHaveBeenCalledWith(
      new URL("http://api.test/api/v1/me/pipeline?limit=20&offset=0&archived=false"),
      expect.objectContaining({ credentials: "include", cache: "no-store" }),
    );
  });

  it.each(PIPELINE_STATUSES)("serializes the %s status filter using the backend contract", async (status) => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      Response.json({ items: [entry], total: 31, limit: 10, offset: 20 }),
    );

    await listPipeline("http://api.test", { status, limit: 10, offset: 20 });

    expect(fetch).toHaveBeenCalledWith(
      new URL(`http://api.test/api/v1/me/pipeline?limit=10&offset=20&archived=false&status=${status}`),
      expect.objectContaining({ credentials: "include", cache: "no-store" }),
    );
  });

  it("maps an unauthorized response to the signed-out error", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 401 }));
    await expect(listPipeline("http://api.test")).rejects.toMatchObject<Partial<PipelineApiError>>({
      status: 401,
      message: "Sign in to view your Pipeline.",
    });
  });

  it("maps HTTP errors and network failures to useful errors", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 503 }));
    await expect(listPipeline("http://api.test")).rejects.toMatchObject({
      status: 503,
      message: "Pipeline request failed (HTTP 503).",
    });

    vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new TypeError("private low-level details"));
    await expect(listPipeline("http://api.test")).rejects.toMatchObject({
      status: null,
      message: "Could not reach the API. Check your connection and retry.",
    });
  });

  it("allows a fresh retry after a failed request and forwards abort signals", async () => {
    const fetch = vi.spyOn(globalThis, "fetch")
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockResolvedValueOnce(Response.json({ items: [entry], total: 1, limit: 20, offset: 0 }));
    const controller = new AbortController();

    await expect(listPipeline("http://api.test", { signal: controller.signal })).rejects.toBeInstanceOf(PipelineApiError);
    await expect(listPipeline("http://api.test", { signal: controller.signal })).resolves.toMatchObject({ total: 1 });
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(fetch.mock.calls[1][1]).toEqual(expect.objectContaining({ signal: controller.signal }));
  });

  it("rejects malformed competition summaries instead of trusting their shape", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      Response.json({ items: [{ ...entry, competition: { ...competition, organizer_names: [4] } }], total: 1, limit: 20, offset: 0 }),
    );
    await expect(listPipeline("http://api.test")).rejects.toMatchObject({
      message: "Unexpected response from the API.",
    });
  });
});
