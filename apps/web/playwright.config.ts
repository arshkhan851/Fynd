import { defineConfig } from "@playwright/test";

if (!process.env.FYND_E2E_WEB_URL || !process.env.FYND_E2E_API_URL || !process.env.FYND_E2E_KEY) {
  throw new Error("Run through the disposable E2E harness; explicit loopback targets are required.");
}
for (const name of ["FYND_E2E_WEB_URL", "FYND_E2E_API_URL"]) {
  const url = new URL(process.env[name]!);
  if (url.hostname !== "127.0.0.1" || url.protocol !== "http:" || !url.port) throw new Error("E2E requires explicit loopback ports");
}
export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  retries: 0,
  timeout: 120_000,
  expect: { timeout: 15_000 },
  reporter: "list",
  use: { baseURL: process.env.FYND_E2E_WEB_URL, browserName: "chromium", actionTimeout: 15_000, trace: "off", screenshot: "off", video: "off" },
});
