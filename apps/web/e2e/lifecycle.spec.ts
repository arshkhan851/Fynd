import { test, expect, type Page, type BrowserContext } from "@playwright/test";

const api = process.env.FYND_E2E_API_URL!;
const headers = { "x-e2e-key": process.env.FYND_E2E_KEY! };
let owner: Page, admin: Page, outsider: Page, cid: number;
const contexts: BrowserContext[] = [];

async function login(page: Page, email: string, destination: string) {
  await page.goto(`/login?next=${encodeURIComponent(destination)}`);
  await page.getByLabel("Email address").fill(email);
  await page.getByRole("button", { name: "Email me a sign-in link" }).click();
  await expect(page.getByRole("heading", { name: "Check your email" })).toBeVisible();
  const mail = await page.request.get(`${api}/__e2e/mail`, { headers, params: { email } });
  expect(mail.status()).toBe(200);
  const { token } = await mail.json();
  // Consume the real, one-use magic link through the browser. No injected sessions.
  await page.goto(`/auth/verify?token=${encodeURIComponent(token)}`);
  await expect(page).toHaveURL(new RegExp(`${destination.replaceAll("/", "\\/")}$`));
  expect((await page.request.get(`${api}/api/v1/auth/me`)).status()).toBe(200);
}

async function submit(action: string, reason: string, title?: string) {
  await owner.goto("/submissions/changes");
  await owner.getByRole("combobox", { name: "Competition", exact: true }).selectOption(String(cid));
  await owner.getByRole("combobox", { name: "Action", exact: true }).selectOption(action);
  if (title) {
    await owner.getByRole("combobox", { name: "title", exact: true }).selectOption("set");
    await owner.getByLabel("New title", { exact: true }).fill(title);
  }
  if (action === "correct" || action === "restore") {
    await owner.getByRole("checkbox").last().check();
  }
  await owner.getByLabel("Reason", { exact: true }).fill(reason);
  await owner.getByRole("button", { name: "Submit for administrator review" }).click();
  await expect(owner.getByRole("status").filter({ hasText: "server confirmed" })).toBeVisible();
  await expect(owner.locator("section").filter({ hasText: reason }).getByRole("heading", { level: 2 })).toContainText("pending");
}

async function decide(reason: string, action: "approve" | "reject", decision: string) {
  await admin.goto("/admin/changes");
  let section = admin.locator("section").filter({ hasText: reason });
  await section.getByLabel("Decision reason").fill(decision);
  await section.getByRole("button", { name: "start-review", exact: true }).click();
  await expect(section.getByRole("heading", { level: 2 })).toContainText("under_review");
  section = admin.locator("section").filter({ hasText: reason });
  await section.getByLabel("Decision reason").fill(decision);
  await section.getByRole("button", { name: action, exact: true }).click();
  await expect(section.getByRole("heading", { level: 2 })).toContainText(action === "approve" ? "applied" : "rejected");
}

test.describe.serial("Integrated lifecycle on disposable PostgreSQL", () => {
  test.beforeAll(async ({ browser }) => {
    for (let i = 0; i < 3; i++) {
      const context = await browser.newContext();
      // External collection is forbidden. This is a transport boundary, not an API mock.
      await context.route("**/*", route => {
        const url = new URL(route.request().url());
        return url.hostname === "127.0.0.1" ? route.continue() : route.abort();
      });
      contexts.push(context);
    }
    [owner, admin, outsider] = await Promise.all(contexts.map(c => c.newPage()));
    admin.on("dialog", dialog => dialog.accept());
    const response = await owner.request.get(`${api}/__e2e/fixture`, { headers });
    expect(response.status()).toBe(200);
    cid = (await response.json()).competition_id;
  });
  test.afterAll(async () => { for (const context of contexts) await context.close(); });

  test("owner signs in, submits correction and sees pending request after refresh", async () => {
    await login(owner, "owner@example.test", "/submissions/changes");
    await submit("correct", "E2E correction request", "E2E Corrected challenge");
    await owner.reload();
    expect((await owner.request.get(`${api}/api/v1/auth/me`)).status()).toBe(200);
    await expect(owner.locator("section").filter({ hasText: "E2E correction request" })).toContainText("pending");
    expect((await owner.request.get(`${api}/competitions/${cid}`)).status()).toBe(200);
    expect((await (await owner.request.get(`${api}/competitions/${cid}`)).json()).title).toBe("E2E Original challenge");
  });

  test("admin compares and approves; canonical detail, search and category filter update", async () => {
    await login(admin, "admin@example.test", "/admin/changes");
    const section = admin.locator("section").filter({ hasText: "E2E correction request" });
    await expect(section.getByRole("table")).toContainText("E2E Original challenge");
    await expect(section.getByRole("table")).toContainText("E2E Corrected challenge");
    await decide("E2E correction request", "approve", "Evidence reviewed");
    await owner.goto(`/competitions/${cid}`);
    await expect(owner.getByRole("heading", { name: "E2E Corrected challenge" })).toBeVisible();
    await expect(owner.getByText("Date only — no closing time provided")).toBeVisible();
    await owner.goto("/");
    await owner.getByLabel("Search competitions").fill("E2E Corrected");
    await owner.getByRole("combobox", { name: "Category", exact: true }).selectOption("e2e-engineering");
    await owner.getByRole("button", { name: "Search", exact: true }).click();
    await expect(owner.getByRole("link", { name: "E2E Corrected challenge" })).toBeVisible();
  });

  test("rejection reason persists and leaves public content unchanged", async () => {
    await submit("correct", "E2E rejected request", "Unapproved title");
    await decide("E2E rejected request", "reject", "Insufficient supporting information");
    await owner.goto("/submissions/changes");
    const section = owner.locator("section").filter({ hasText: "E2E rejected request" });
    await expect(section).toContainText("rejected");
    await expect(section).toContainText("Insufficient supporting information");
    await owner.goto(`/competitions/${cid}`);
    await expect(owner.getByRole("heading", { name: "E2E Corrected challenge" })).toBeVisible();
  });

  test("stale approval produces real 409 without false success or automatic rebase", async () => {
    await submit("correct", "E2E stale request", "Stale title");
    await admin.goto("/admin/changes");
    const section = admin.locator("section").filter({ hasText: "E2E stale request" });
    await section.getByLabel("Decision reason").fill("Reviewing current request");
    await section.getByRole("button", { name: "start-review" }).click();
    await expect(section.getByRole("heading", { level: 2 })).toContainText("under_review");
    await section.getByLabel("Decision reason").fill("Approve reviewed proposal");
    expect((await admin.request.post(`${api}/__e2e/advance-revision`, { headers })).status()).toBe(200);
    const conflict = admin.waitForResponse(r => r.url().endsWith("/approve"));
    await section.getByRole("button", { name: "approve", exact: true }).click();
    expect((await conflict).status()).toBe(409);
    await expect(admin.locator("main").getByRole("alert")).toContainText("Conflict");
    await expect(section.getByRole("heading", { level: 2 })).toContainText("under_review");
    await admin.reload();
    await expect(section.getByRole("button", { name: "approve", exact: true })).toBeDisabled();
    await section.getByLabel("Decision reason").fill("Superseded; submit against current revision");
    await section.getByRole("button", { name: "reject", exact: true }).click();
    await expect(section.getByRole("heading", { level: 2 })).toContainText("rejected");
  });

  test("saved listing communicates cancellation, removal and approved restoration", async () => {
    await owner.goto(`/competitions/${cid}`);
    await owner.getByRole("button", { name: "Save opportunity", exact: true }).click();
    await expect(owner.getByRole("button", { name: "Saved", exact: true })).toBeVisible();
    await owner.goto("/saved-opportunities");
    await expect(owner.getByRole("link", { name: "E2E Corrected challenge" })).toBeVisible();
    expect((await (await admin.request.get(`${api}/api/v1/saved-opportunities`)).json()).items).toEqual([]);
    await submit("cancel", "E2E cancellation");
    await decide("E2E cancellation", "approve", "Cancellation verified");
    await owner.goto(`/competitions/${cid}`);
    await expect(owner.getByRole("status").filter({ hasText: "Cancelled" })).toBeVisible();
    await expect(owner.getByRole("link", { name: "Registration", exact: true })).toHaveCount(0);
    await owner.goto("/saved-opportunities");
    await expect(owner.getByText("Cancelled — this competition is no longer active.")).toBeVisible();
    await submit("remove", "E2E removal");
    await decide("E2E removal", "approve", "Withdrawal verified");
    await owner.goto("/saved-opportunities");
    await expect(owner.getByText("Unavailable opportunity", { exact: true })).toBeVisible();
    await expect(owner.getByRole("link", { name: "Unavailable opportunity" })).toHaveCount(0);
    expect((await owner.request.get(`${api}/competitions/${cid}`)).status()).toBe(404);
    await owner.goto("/?q=E2E");
    await expect(owner.getByRole("link", { name: "E2E Corrected challenge" })).toHaveCount(0);
    await submit("restore", "E2E restoration");
    await decide("E2E restoration", "approve", "Restoration verified");
    await owner.goto("/saved-opportunities");
    await expect(owner.getByRole("link", { name: "E2E Corrected challenge" })).toBeVisible();
    await owner.getByRole("button", { name: /Remove .* from saved opportunities/ }).click();
    await expect(owner.getByRole("heading", { name: "No saved opportunities yet" })).toBeVisible();
  });

  test("direct URLs, private requests, admin APIs and expired sessions remain protected", async () => {
    await outsider.goto("/admin/changes");
    await expect(outsider.locator("main").getByRole("alert")).toContainText("sign in");
    expect((await outsider.request.get(`${api}/api/v1/admin/competition-changes`)).status()).toBe(401);
    await login(outsider, "outsider@example.test", "/submissions/changes");
    await expect(outsider.getByText("No requests on this page.")).toBeVisible();
    expect(await (await outsider.request.get(`${api}/api/v1/competition-changes/me`)).json()).toEqual([]);
    expect((await outsider.request.post(`${api}/api/v1/competitions/${cid}/change-requests`, {
      data: { schema_version: 1, base_revision: 4, action: "remove", reason: "Forbidden", changes: {} },
    })).status()).toBe(403);
    expect((await outsider.request.get(`${api}/api/v1/admin/competition-changes`)).status()).toBe(403);
    await outsider.goto("/admin/changes");
    await expect(outsider.locator("main").getByRole("alert")).toContainText("Administrator access");
    await contexts[0].clearCookies();
    await owner.goto("/submissions/changes");
    await expect(owner.locator("main").getByRole("alert")).toContainText("sign in");
    await expect(owner.locator("section")).toHaveCount(0);
  });

  test("mobile review remains usable without page overflow", async () => {
    await admin.goto("/admin/changes");
    await expect(admin.locator("section").first()).toBeVisible();
    await admin.screenshot({ path: "test-results/lifecycle-desktop.png", fullPage: true });
    await admin.setViewportSize({ width: 390, height: 844 });
    await admin.goto("/admin/changes");
    await expect(admin.getByRole("heading", { name: "Published listing review" })).toBeVisible();
    await expect(admin.locator("section").first()).toBeVisible();
    await expect(admin.getByRole("region", { name: "Before and after comparison" }).first()).toBeVisible();
    expect(await admin.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await admin.screenshot({ path: "test-results/lifecycle-mobile.png", fullPage: true });
  });

  test("logout revokes the original server session and stays signed out after refresh", async () => {
    await admin.goto("/admin/changes");
    const original = await contexts[1].cookies(api);
    await admin.getByLabel("Account menu").click();
    const logout = admin.waitForResponse(r => r.url().endsWith("/api/v1/auth/logout"));
    await admin.getByRole("button", { name: "Log out", exact: true }).click();
    expect((await logout).status()).toBe(200);
    expect((await admin.request.get(`${api}/api/v1/auth/me`)).status()).toBe(401);
    // Restore only in-memory cookies to prove server-side revocation, not just deletion.
    await contexts[1].addCookies(original);
    expect((await admin.request.get(`${api}/api/v1/auth/me`)).status()).toBe(401);
    await contexts[1].clearCookies();
    await admin.reload();
    await expect(admin.locator("main").getByRole("alert")).toContainText("sign in");
  });
});
