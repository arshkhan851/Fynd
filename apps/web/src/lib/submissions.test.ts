import { afterEach, describe, expect, it, vi } from "vitest";

import { toggleCategory } from "./category-selection";
import { createSubmission, getCurrentUser, logoutCurrentUser, requestMagicLink, signInReturnPath, verifyMagicLink, verifyMagicLinkOnce } from "./submissions";

it("keeps sign-in redirects local even after browser URL normalization", () => {
  for (const path of [null, "https://example.org", "//example.org", "/\\example.org", "/\t/example.org"]) {
    expect(signInReturnPath(path)).toBe("/");
  }
  expect(signInReturnPath("/saved?page=2#list")).toBe("/saved?page=2#list");
});
import { CURRENT_CONSENT_DECLARATION_TEXT, CURRENT_CONSENT_DECLARATION_VERSION } from "./submission-consent";

afterEach(() => vi.restoreAllMocks());

describe("submission API client", () => {
  it("checks the authenticated user with cookie credentials", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({ id: "u1", email: "student@example.org", is_admin: false }));
    expect(await getCurrentUser("http://api.test")).toMatchObject({ id: "u1" });
    expect(fetch.mock.calls[0][0]).toEqual(new URL("http://api.test/api/v1/auth/me"));
    expect(fetch.mock.calls[0][1]).toMatchObject({ credentials: "include", cache: "no-store" });
  });

  it("returns signed out for an unauthorized session", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 401 }));
    expect(await getCurrentUser("http://api.test")).toBeNull();
  });

  it("does not treat server errors as signed out", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 503 }));
    await expect(getCurrentUser("http://api.test")).rejects.toThrow("HTTP 503");
  });

  it("logs out through the credentialed auth endpoint", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({ message: "Logged out" }));
    await logoutCurrentUser("http://api.test");
    expect(fetch.mock.calls[0][0]).toEqual(new URL("http://api.test/api/v1/auth/logout"));
    expect(fetch.mock.calls[0][1]).toMatchObject({ method: "POST", credentials: "include", cache: "no-store" });
  });

  it("sanitizes logout failures", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 503 }));
    await expect(logoutCurrentUser("http://api.test")).rejects.toThrow("Could not log out. Please try again.");
  });

  it("requests and verifies magic links against existing auth endpoints", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(null, { status: 202 }));
    await requestMagicLink("http://api.test", "student@example.org");
    expect(fetch.mock.calls[0][0]).toEqual(new URL("http://api.test/api/v1/auth/request-link"));
    fetch.mockResolvedValueOnce(Response.json({ message: "Successfully authenticated." }));
    await verifyMagicLink("http://api.test", "opaque-token");
    expect(fetch.mock.calls[1][0]).toEqual(new URL("http://api.test/api/v1/auth/verify"));
  });

  it("coalesces duplicate verification attempts for one magic token", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({ message: "ok" }));
    await Promise.all([
      verifyMagicLinkOnce("http://api.test", "single-use-token-unique"),
      verifyMagicLinkOnce("http://api.test", "single-use-token-unique"),
    ]);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("sends the exact current consent declaration and event schema", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({ id: 8, status: "pending", title: "Campus Hack" }, { status: 201 }));
    let selection = { selectedIds: [] as number[], primaryId: null as number | null };
    selection = toggleCategory(selection, 37);
    selection = toggleCategory(selection, 52);
    selection = { ...selection, primaryId: 52 };
    await createSubmission("http://api.test", {
      title: "Campus Hack", description: "Build things", organizer_name: "Club",
      organizer_email: "club@example.org", official_url: "https://club.example.org",
      registration_url: "https://club.example.org/register", format: "online",
      registration_deadline_on: "2026-12-01", event_starts_on: "2026-12-05",
      event_ends_on: "2026-12-06", registration_price_status: "free",
      category_ids: selection.selectedIds, primary_category_id: selection.primaryId, consentAccepted: true,
    });
    const request = fetch.mock.calls[0][1];
    const body = JSON.parse(String(request?.body));
    expect(fetch.mock.calls[0][0]).toEqual(new URL("http://api.test/api/v1/submissions"));
    expect(body).toMatchObject({
      category_ids: [37, 52], primary_category_id: 52,
      consent: { declaration_version: CURRENT_CONSENT_DECLARATION_VERSION, declaration_text: CURRENT_CONSENT_DECLARATION_TEXT },
    });
    expect(body.submitter_user_id).toBeUndefined();
  });
});
