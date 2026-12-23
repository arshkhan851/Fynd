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

// Bound negative request assertions after React effects and the global RSC refresh.
async function settle(page: Page) {
  await page.waitForLoadState("networkidle");
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
}

async function savedSessionLifecycle(page: Page) {
  const endpoint = `${api}/api/v1/saved-opportunities`;
  const isList = (url: string) => new URL(url).pathname === "/api/v1/saved-opportunities";
  let gets = 0;
  const count = (request: import("@playwright/test").Request) => {
    if (request.method() === "GET" && isList(request.url())) gets++;
  };
  page.on("request", count);
  const signedOut = page.getByRole("heading", { name: "Sign in to view your saved opportunities" });
  const saved = page.getByRole("link", { name: "E2E Corrected challenge", exact: true });
  async function logout() {
    await page.getByLabel("Account menu").click();
    const response = page.waitForResponse(r => r.url().endsWith("/api/v1/auth/logout"));
    await page.getByRole("button", { name: "Log out", exact: true }).click();
    expect((await response).status()).toBe(200);
    await expect(signedOut).toBeVisible();
  }
  await test.step("authenticated focus refreshes the mounted saved list", async () => {
    await settle(page);
    const before = gets;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect.poll(() => gets).toBe(before + 1);
    await expect(saved).toBeVisible();
    await settle(page);
    expect(gets).toBe(before + 1);
  });
  await test.step("pagination and logout from a later page", async () => {
    const response = await page.request.get(endpoint);
    expect(response.status()).toBe(200);
    const template = (await response.json()).items[0];
    expect(template).toBeTruthy();
    await page.route(`${endpoint}?*`, async route => {
      const offset = Number(new URL(route.request().url()).searchParams.get("offset"));
      const items = Array.from({ length: offset === 0 ? 20 : 1 }, (_, i) => ({
        ...template, competition_id: 10000 + offset + i, title: `Pagination fixture ${offset + i + 1}`,
      }));
      await route.fulfill({ json: { items, total: 21, limit: 20, offset } });
    });
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.getByRole("link", { name: "Pagination fixture 1", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Next", exact: true }).click();
    await expect(page.getByRole("link", { name: "Pagination fixture 21", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Next", exact: true })).toBeDisabled();
    await page.getByRole("button", { name: "Previous", exact: true }).click();
    await expect(page.getByRole("link", { name: "Pagination fixture 1", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Next", exact: true }).click();
    await expect(page.getByRole("link", { name: "Pagination fixture 21", exact: true })).toBeVisible();
    const before = gets;
    await logout();
    await settle(page);
    expect(gets).toBe(before);
    await page.unroute(`${endpoint}?*`);
  });
  await test.step("signed-out focus skips GET; genuine login plus login notification refreshes mounted list", async () => {
    const before = gets;
    await page.evaluate(() => { window.dispatchEvent(new Event("focus")); document.dispatchEvent(new Event("visibilitychange")); });
    await settle(page);
    expect(gets).toBe(before);
    // Establish a real cookie through the mailbox in a second tab, then exercise
    // the same-window notification contract explicitly (not cross-tab sync).
    const authPage = await page.context().newPage();
    try { await login(authPage, "owner@example.test", "/saved-opportunities"); }
    finally { await authPage.close(); }
    await page.evaluate(() => window.dispatchEvent(new Event("fynd:auth-login")));
    await expect(saved).toBeVisible();
    expect(gets).toBeGreaterThan(before);
    await page.reload();
    await expect(saved).toBeVisible();
  });
  await test.step("held successful response cannot restore saved data after real logout", async () => {
    await settle(page);
    let release!: () => void;
    let captured!: () => void;
    const held = new Promise<void>(resolve => { release = resolve; });
    const ready = new Promise<void>(resolve => { captured = resolve; });
    await page.route(`${endpoint}?*`, async route => {
      const response = await route.fetch();
      expect(response.status()).toBe(200);
      captured();
      await held;
      await route.fulfill({ response });
    }, { times: 1 });
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await ready;
    try { await logout(); } finally { release(); }
    await settle(page);
    await expect(signedOut).toBeVisible();
    await expect(saved).toHaveCount(0);
    const before = gets;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await settle(page);
    expect(gets).toBe(before);
  });
  await test.step("real logout/login restores saved data; unmount ignores held data and removes focus listener", async () => {
    await login(page, "owner@example.test", "/saved-opportunities");
    await expect(saved).toBeVisible();
    await settle(page);
    let release!: () => void;
    let captured!: () => void;
    const held = new Promise<void>(resolve => { release = resolve; });
    const ready = new Promise<void>(resolve => { captured = resolve; });
    await page.route(`${endpoint}?*`, async route => {
      const response = await route.fetch();
      captured();
      await held;
      await route.fulfill({ response });
    }, { times: 1 });
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await ready;
    try {
      await saved.click();
      await expect(page).toHaveURL(new RegExp(`/competitions/${cid}$`));
      await expect(page.getByRole("heading", { name: "E2E Corrected challenge", exact: true })).toBeVisible();
    } finally { release(); }
    await settle(page);
    const before = gets;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await settle(page);
    expect(gets).toBe(before);
    await expect(page.getByRole("heading", { name: "Saved Opportunities", exact: true })).toHaveCount(0);
    await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Saved Opportunities", exact: true }).click();
    await expect(saved).toBeVisible();
    await settle(page);
    const mounted = gets;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect.poll(() => gets).toBe(mounted + 1);
    await settle(page);
    expect(gets).toBe(mounted + 1);
  });
  page.off("request", count);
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
    await savedSessionLifecycle(owner);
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
