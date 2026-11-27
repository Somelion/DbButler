import { defineConfig } from "@playwright/test";

// Points at an already running DbButler (it never starts one itself).
// DBBUTLER_URL defaults to the docker-compose UI as seen from a container
// on the host network.
export default defineConfig({
  testDir: ".",
  timeout: 180_000,
  reporter: [["list"]],
  use: {
    baseURL: process.env.DBBUTLER_URL ?? "http://localhost:5173",
    viewport: { width: 1440, height: 900 },
    ignoreHTTPSErrors: true,
  },
});
