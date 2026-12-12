import { afterEach, describe, expect, it, vi } from "vitest";
import { changeApi, ChangeApiError } from "./competition-changes";
import { availabilityLabel } from "./competition-trust";

afterEach(() => vi.unstubAllGlobals());

describe("lifecycle API contract", () => {
  it("passes explicit revision and credentials without caching", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ status: "applied" })));
    vi.stubGlobal("fetch", fetch);
    const body = { expected_revision: 7, reason: "Reviewed" };
    await changeApi("http://127.0.0.1:4000", "/admin/competition-changes/id/approve", body);
    expect(fetch).toHaveBeenCalledWith(new URL("http://127.0.0.1:4000/api/v1/admin/competition-changes/id/approve"), expect.objectContaining({ method: "POST", credentials: "include", cache: "no-store", body: JSON.stringify(body) }));
  });
  it.each([[401, "sign in"], [403, "permission"], [404, "no longer available"], [409, "Conflict"], [422, "Check the fields"]])("handles HTTP %i", async (status, message) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: status === 409 ? "revision is stale" : [] }), { status })));
    await expect(changeApi("http://127.0.0.1:4000", "/request")).rejects.toThrow(message);
  });
  it("distinguishes access failure so private records can be cleared", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 401 })));
    await expect(changeApi("http://127.0.0.1:4000", "/request")).rejects.toBeInstanceOf(ChangeApiError);
  });
  it("does not imply active availability when lifecycle facts are absent", () => {
    expect(availabilityLabel({})).toContain("could not be verified");
    expect(availabilityLabel({ availability: "unavailable" })).toContain("withdrawn");
    expect(availabilityLabel({ availability: "cancelled" })).toContain("no longer active");
    expect(availabilityLabel({ availability: "published" })).toBe("Published");
  });
});
