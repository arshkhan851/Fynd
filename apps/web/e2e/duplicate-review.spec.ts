import { test, expect, type BrowserContext, type Page } from "@playwright/test";

const api = process.env.FYND_E2E_API_URL!;
const headers = { "x-e2e-key": process.env.FYND_E2E_KEY! };

const DUP_ADMIN_EMAIL = "dup-admin@example.test";
const DUP_USER_EMAIL = "dup-user@example.test";

type FixtureResponse = {
  pair_primary: { a_id: number; b_id: number; survivor_id: number };
  pair_stale: { a_id: number; b_id: number; advance_id: number };
};

async function login(page: Page, email: string, destination: string) {
  await page.goto(`/login?next=${encodeURIComponent(destination)}`);
  await page.getByLabel("Email address").fill(email);
  await page.getByRole("button", { name: "Email me a sign-in link" }).click();
  await expect(page.getByRole("heading", { name: "Check your email" })).toBeVisible();
  const mail = await page.request.get(`${api}/__e2e/mail`, { headers, params: { email } });
  expect(mail.status()).toBe(200);
  const { token } = await mail.json();
  await page.goto(`/auth/verify?token=${encodeURIComponent(token)}`);
  await expect(page).toHaveURL(new RegExp(`${destination.replaceAll("/", "\\/")}$`));
}

test.describe.serial("Duplicate review browser E2E on disposable PostgreSQL", () => {
  let fixture: FixtureResponse;
  let adminContext: BrowserContext;
  let userContext: BrowserContext;
  let adminPage: Page;
  let userPage: Page;

  test.beforeAll(async ({ browser, request }) => {
    const response = await request.post(`${api}/__e2e/duplicate-fixture`, { headers });
    expect(response.status()).toBe(200);
    fixture = await response.json();

    adminContext = await browser.newContext();
    userContext = await browser.newContext();
    adminPage = await adminContext.newPage();
    userPage = await userContext.newPage();
    adminPage.on("dialog", (dialog) => dialog.accept());
  });

  test.afterAll(async ({ request }) => {
    await adminContext.close();
    await userContext.close();
    // Reset test-harness rate-limit counters so subsequent lifecycle/pipeline specs keep their full IP budget.
    const reset = await request.post(`${api}/__e2e/duplicate-reset-rate-limits`, { headers });
    expect(reset.status()).toBe(200);
  });

  test("rejects signed-out and non-admin access without leaking titles", async ({ request }) => {
    const anon = await request.get(`${api}/api/v1/admin/duplicates`);
    expect(anon.status()).toBe(401);

    await login(userPage, DUP_USER_EMAIL, "/admin/discovery");
    const forbidden = await userPage.request.get(`${api}/api/v1/admin/duplicates`);
    expect(forbidden.status()).toBe(403);
    const forbiddenDetail = await userPage.request.get(
      `${api}/api/v1/admin/duplicates/${fixture.pair_primary.a_id}/${fixture.pair_primary.b_id}`,
    );
    expect(forbiddenDetail.status()).toBe(403);
    await expect(userPage.getByText("Dup Browser Alpha Hackathon")).toHaveCount(0);
    await expect(userPage.getByText("Dup Browser Secret Manual")).toHaveCount(0);
  });

  test("queue redaction, detail redaction, classify, survivor selection, consolidate and reverse", async () => {
    await login(adminPage, DUP_ADMIN_EMAIL, "/admin/discovery");
    const section = adminPage.getByRole("region", { name: "Potential duplicates" });
    await expect(section).toBeVisible();

    // Queue shows authorized title and redacts unauthorized manual-sourced title.
    await expect(section.getByText(/Dup Browser Alpha Hackathon/)).toBeVisible();
    await expect(section.getByText(/Restricted \(current_authorization_denied\)/)).toBeVisible();
    await expect(section.getByText("Dup Browser Secret Manual")).toHaveCount(0);

    const primaryRow = section.locator("li").filter({ hasText: "Dup Browser Alpha Hackathon" });
    await primaryRow.getByRole("button", { name: "Compare records", exact: true }).click();

    const detail = section.getByRole("article", { name: "Duplicate comparison" });
    await expect(detail).toBeVisible();
    await expect(detail.getByText(/alpha labs/)).toBeVisible();
    const summaries = detail.locator("summary");
    await expect(summaries).toHaveCount(2);
    await summaries.nth(0).click();
    await summaries.nth(1).click();
    await expect(detail.getByText("Authorized excerpt alpha")).toBeVisible();
    await expect(detail.getByText("Value and excerpt withheld (provenance_unresolved).")).toBeVisible();
    await expect(detail.getByText("Dup Browser Secret Manual")).toHaveCount(0);
    await expect(detail.getByText("SHOULD_NOT_APPEAR_IN_BROWSER")).toHaveCount(0);

    // Step 1: Classify with dedicated classification reason (no redirect).
    const classifyBtn = detail.getByRole("button", { name: "Classify same occurrence", exact: true });
    await expect(classifyBtn).toBeDisabled();
    await detail.getByLabel("Classification reason (required)").fill("Same event confirmed in browser");
    await expect(classifyBtn).toBeEnabled();
    await classifyBtn.click();
    await expect(section.getByRole("status").filter({ hasText: "No redirect occurred" })).toBeVisible();
    await expect(detail.getByText(/Lifecycle:.*classified_same/)).toBeVisible();

    // Step 2: Consolidate with separate reason and un-preselected survivor.
    const consolidateFieldset = detail.getByRole("group", { name: /Step 2: Consolidate/ });
    await expect(consolidateFieldset).toBeVisible();
    const survivorSelect = consolidateFieldset.getByLabel("Canonical survivor (not preselected)");
    await expect(survivorSelect).toHaveValue("");
    const consolidateBtn = consolidateFieldset.getByRole("button", {
      name: "Confirm consolidation redirect",
      exact: true,
    });
    await expect(consolidateBtn).toBeDisabled();
    await consolidateFieldset
      .getByLabel("Consolidation reason (required)")
      .fill("Keep authorized record as survivor");
    await expect(consolidateBtn).toBeDisabled();
    await survivorSelect.selectOption(String(fixture.pair_primary.survivor_id));
    await expect(consolidateBtn).toBeEnabled();
    await consolidateBtn.click();

    await expect(detail.getByText(/Lifecycle:.*active_consolidation/)).toBeVisible();
    await expect(detail.getByText(`redirects to ${fixture.pair_primary.survivor_id}`)).toBeVisible();

    // Reversal uses its own dedicated reason field.
    const history = detail.getByRole("region", { name: "Duplicate decision history" });
    const reverseBtn = history.getByRole("button", { name: "Reverse consolidation", exact: true });
    await expect(reverseBtn).toBeDisabled();
    await history.getByLabel("Reversal reason (required)").fill("Undo consolidation in browser");
    await expect(reverseBtn).toBeEnabled();
    await reverseBtn.click();

    await expect(
      section.getByRole("status").filter({ hasText: "Previously consolidated; reversed; re-review required." }),
    ).toBeVisible();
    await expect(detail.getByText(`redirects to ${fixture.pair_primary.survivor_id}`)).toHaveCount(0);
    await expect(detail.getByText(/Lifecycle:.*reversed_re_review_required/)).toBeVisible();
  });

  test("stale 409 conflict refreshes without automatic retry", async ({ request }) => {
    const section = adminPage.getByRole("region", { name: "Potential duplicates" });
    const staleRow = section.locator("li").filter({ hasText: "Dup Stale Record C" });
    await staleRow.getByRole("button", { name: "Compare records", exact: true }).click();

    const detail = section.getByRole("article", { name: "Duplicate comparison" });
    await expect(detail.getByText("Dup Stale Record C").first()).toBeVisible();

    // Advance revision server-side through the real canonical writer.
    const advance = await request.post(
      `${api}/__e2e/duplicate-advance-revision?competition_id=${fixture.pair_stale.advance_id}`,
      { headers },
    );
    expect(advance.status()).toBe(200);

    let classifyPosts = 0;
    adminPage.on("request", (req) => {
      if (req.method() === "POST" && req.url().endsWith("/classify")) classifyPosts += 1;
    });

    const reasonInput = detail.getByLabel("Classification reason (required)");
    await reasonInput.fill("Attempt stale classification");
    await detail.getByRole("button", { name: "Classify same occurrence", exact: true }).click();

    await expect(
      section.getByRole("alert").filter({ hasText: "These records changed. Current data was refreshed" }),
    ).toBeVisible();
    expect(classifyPosts).toBe(1);
    await expect(detail.getByText(/revision 1/)).toBeVisible();
    await expect(detail.getByLabel("Classification reason (required)")).toHaveValue("");
  });
});
