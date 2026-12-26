import { test, expect, type Page } from "@playwright/test";

const api = process.env.FYND_E2E_API_URL!;
const headers = { "x-e2e-key": process.env.FYND_E2E_KEY! };

const PIPELINE_OWNER_EMAIL = "pipeline-owner@example.test";
const PIPELINE_OUTSIDER_EMAIL = "pipeline-outsider@example.test";

async function login(page: Page, email: string) {
  await page.goto("/login?next=%2Fpipeline");
  await page.getByLabel("Email address").fill(email);
  await page.getByRole("button", { name: "Email me a sign-in link" }).click();
  await expect(page.getByRole("heading", { name: "Check your email" })).toBeVisible();
  const response = await page.request.get(`${api}/__e2e/mail`, { headers, params: { email } });
  expect(response.status()).toBe(200);
  const { token } = await response.json();
  await page.goto(`/auth/verify?token=${encodeURIComponent(token)}`);
  await expect(page).toHaveURL(/\/pipeline$/);
}

async function logout(page: Page) {
  await page.getByLabel("Account menu").click();
  const response = page.waitForResponse((item) => item.url().endsWith("/api/v1/auth/logout"));
  await page.getByRole("button", { name: "Log out", exact: true }).click();
  expect((await response).status()).toBe(200);
  await expect(page.getByRole("heading", { name: "Sign in to view your Pipeline" })).toBeVisible();
}

test.describe.serial("Pipeline browser acceptance on disposable PostgreSQL", () => {
  test.beforeAll(async ({ request }) => {
    const response = await request.post(`${api}/__e2e/pipeline-fixture`, { headers });
    expect(response.status()).toBe(200);
    expect(await response.json()).toEqual({ public_entries: 22, unavailable_entries: 3 });
  });

  test("signed-out guidance, public summaries, unavailable rows, status filters and pagination", async ({ page }) => {
    await page.goto("/pipeline");
    await expect(page.getByRole("heading", { name: "Sign in to view your Pipeline" })).toBeVisible();
    await login(page, PIPELINE_OWNER_EMAIL);

    await expect(page.getByRole("heading", { name: "My Pipeline" })).toBeVisible();
    const competitionLink = page.getByRole("link", { name: "Pipeline Browser Competition 22", exact: true });
    await expect(competitionLink).toBeVisible();
    const competitionArticle = page.getByRole("article").filter({ has: competitionLink });
    await expect(competitionArticle).toHaveCount(1);
    await expect(competitionArticle.getByText("Organized by Pipeline Browser Organizer", { exact: true })).toBeVisible();
    await expect(competitionArticle.getByText("Deadline: 2027-03-04", { exact: true })).toBeVisible();
    await expect(competitionArticle.getByText("Event starts: 2027-03-10", { exact: true })).toBeVisible();
    await expect(competitionArticle.getByText("Event ends: 2027-03-12", { exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Opportunity no longer available" })).toHaveCount(3);

    const filter = page.getByLabel("Filter by status");
    await filter.selectOption("completed");
    await expect(page.getByText("Your status: Completed")).toHaveCount(3);
    await filter.selectOption("");
    await page.getByRole("button", { name: "Next", exact: true }).click();
    await expect(page.getByText("Showing 21 to 25 of 25")).toBeVisible();
    await expect(page.getByRole("button", { name: "Next", exact: true })).toBeDisabled();
  });

  test("API failure retry, logout clearing and correct user data after login", async ({ page }) => {
    let failedRequests = 0;
    await page.route(
      (url) => new URL(url).pathname === "/api/v1/me/pipeline" && url.search.length > 0,
      async (route) => {
        failedRequests += 1;
        await route.fulfill({ status: 503, json: { detail: "Pipeline unavailable" } });
      },
      { times: 1 },
    );

    await login(page, PIPELINE_OWNER_EMAIL);
    const pipelineAlert = page.getByRole("main").getByRole("alert");
    await expect(pipelineAlert).toContainText("HTTP 503");
    await pipelineAlert.getByRole("button", { name: "Retry", exact: true }).click();
    await expect(page.getByRole("link", { name: "Pipeline Browser Competition 22" })).toBeVisible();
    expect(failedRequests).toBe(1);

    await logout(page);
    await expect(page.getByText("Pipeline Browser Competition 22")).toHaveCount(0);
    await login(page, PIPELINE_OUTSIDER_EMAIL);
    await expect(page.getByRole("heading", { name: "No pipeline entries match" })).toBeVisible();
    await expect(page.getByText("Pipeline Browser Competition 22")).toHaveCount(0);

    await logout(page);
    await login(page, PIPELINE_OWNER_EMAIL);
    await expect(page.getByRole("link", { name: "Pipeline Browser Competition 22" })).toBeVisible();
  });
});
