import { afterEach, expect, it, vi } from "vitest";
import {
  classifyDuplicate,
  confirmDuplicateAction,
  consolidateDuplicate,
  decideDuplicate,
  decideEvidence,
  duplicateApi,
  reverseDuplicate,
  reviewApi,
  ReviewApiError,
  safeSourceUrl,
} from "./discovery-review";
import { classifyEvidence, type Evidence } from "./discovery-review";
afterEach(() => vi.unstubAllGlobals());
it("classifies freshness and competing observations without asserting verification", () => {
  const now = Date.parse("2026-12-16T00:00:00Z");
  const item: Evidence = { id: 1, field_name: "title", observed_value: { title: "One" }, evidence_excerpt: null, observed_at: "2026-12-15T00:00:00Z", review_state: "selected", confidence: null };
  expect(classifyEvidence(item, [item], now)).toBe("Accepted; independently unverified");
  expect(classifyEvidence(item, [item, { ...item, id: 2, observed_value: { title: "Two" } }], now)).toBe("Conflicting observations");
  expect(classifyEvidence({ ...item, observed_at: "2026-10-01" }, [item], now)).toContain("Stale");
  expect(classifyEvidence({ ...item, observed_at: "invalid" }, [item], now)).toContain("Unverified");
});
it("accepts with the displayed revision and authenticated credentials", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response("{}")); vi.stubGlobal("fetch", fetch);
  await decideEvidence("http://127.0.0.1:8000", 12, "accept", 7);
  expect(fetch).toHaveBeenCalledWith(new URL("http://127.0.0.1:8000/api/v1/admin/evidence/12/accept"), expect.objectContaining({ credentials: "include", method: "POST", body: '{"expected_revision":7}' }));
});
it.each([401, 403, 409, 422, 503])("preserves HTTP %i without retrying mutations", async status => {
  const fetch = vi.fn().mockResolvedValue(new Response("{}", { status })); vi.stubGlobal("fetch", fetch);
  await expect(decideEvidence("http://localhost:8000", 12, "accept", 7)).rejects.toMatchObject({ status });
  expect(fetch).toHaveBeenCalledTimes(1);
});
it("loads previously reviewed competition context without caching", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response('{"sources":[]}')); vi.stubGlobal("fetch", fetch);
  await expect(reviewApi("http://localhost:8000", "/competitions/5")).resolves.toEqual({ sources: [] });
  expect(fetch).toHaveBeenCalledWith(expect.any(URL), expect.objectContaining({ method: "GET", cache: "no-store" }));
});
it("represents conflicts distinctly", () => expect(new ReviewApiError(409, "stale").status).toBe(409));
it.each(["javascript:alert(1)", "https://user:password@example.test", "broken"])("does not link unsafe source %s", value => expect(safeSourceUrl(value)).toBeUndefined());

it("requires a survivor and a reason before opening the consequential confirmation", () => {
  const confirm = vi.fn((message: string) => Boolean(message));
  expect(confirmDuplicateAction("confirmed_same", null, "reason", confirm)).toBe(false);
  expect(confirmDuplicateAction("confirmed_same", "Canonical", " ", confirm)).toBe(false);
  expect(confirm).not.toHaveBeenCalled();
  expect(confirmDuplicateAction("confirmed_same", "Canonical", "same official event", confirm)).toBe(true);
  expect(confirm).toHaveBeenCalledTimes(1);
  expect(confirm.mock.calls[0][0]).toContain("Canonical");
});

it("submits duplicate decisions once with both displayed revisions and explicit survivor", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ status: "recorded" }));
  vi.stubGlobal("fetch", fetch);
  await decideDuplicate("http://127.0.0.1:8000", 3, 9, {
    action: "confirmed_same", reason: "same official event",
    expected_a_revision: 4, expected_b_revision: 7, canonical_competition_id: 9,
  });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith(
    new URL("http://127.0.0.1:8000/api/v1/admin/duplicates/3/9/decision"),
    expect.objectContaining({
      method: "POST", credentials: "include", cache: "no-store",
      body: JSON.stringify({
        action: "confirmed_same", reason: "same official event",
        expected_a_revision: 4, expected_b_revision: 7, canonical_competition_id: 9,
      }),
    }),
  );
});

it("surfaces stale duplicate conflicts and never automatically retries", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ detail: "stale revisions" }, { status: 409 }));
  vi.stubGlobal("fetch", fetch);
  await expect(duplicateApi("http://localhost:8000", "/3/9/decision", { action: "confirmed_distinct" }))
    .rejects.toMatchObject({ status: 409, message: expect.stringContaining("refreshed") });
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("posts reversal once with both current revisions and impact token", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ status: "recorded" }));
  vi.stubGlobal("fetch", fetch);
  await reverseDuplicate("http://localhost:8000", "evt-1", {
    reason: "undo incorrect match",
    expected_a_revision: 5,
    expected_b_revision: 8,
    expected_review_revision: 2,
    impact_token: "dup-reversal-impact-v1:abc",
  });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][1]).toMatchObject({
    method: "POST", body: JSON.stringify({
      reason: "undo incorrect match",
      expected_a_revision: 5,
      expected_b_revision: 8,
      expected_review_revision: 2,
      impact_token: "dup-reversal-impact-v1:abc",
    }),
  });
});

it("keeps classification and consolidation requests separate", async () => {
  const fetch = vi.fn().mockImplementation(async () => Response.json({ status: "recorded" }));
  vi.stubGlobal("fetch", fetch);
  await classifyDuplicate("http://localhost:8000", 3, 9, {
    action: "classified_same",
    reason: "same occurrence",
    expected_a_revision: 0,
    expected_b_revision: 0,
    expected_review_revision: 0,
    expected_classification_event_id: null,
    assessment_digest: "dup-assess-v1:abc",
  });
  await consolidateDuplicate("http://localhost:8000", 3, 9, {
    survivor_competition_id: 9,
    reason: "keep 9",
    expected_a_revision: 0,
    expected_b_revision: 0,
    expected_review_revision: 1,
    classification_event_id: "cls-1",
    impact_token: "dup-impact-v1:def",
  });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls[0][0].toString()).toContain("/3/9/classify");
  expect(fetch.mock.calls[1][0].toString()).toContain("/3/9/consolidate");
});
