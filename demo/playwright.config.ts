import { defineConfig } from "@playwright/test";

const BASE = "/Rocket-Telemetry-Monitor/";
const PORT = 4173;

/** Smoke test of the production build as GitHub Pages serves it (under BASE). Chromium only; Playwright stops the preview server. */
export default defineConfig({
  testDir: "smoke",
  testMatch: "*.smoke.ts", // not *.spec.ts, which vitest would also pick up
  reporter: "line",
  use: { baseURL: `http://localhost:${PORT}${BASE}`, browserName: "chromium" },
  webServer: {
    command: `npx vite preview --base ${BASE} --port ${PORT} --strictPort`,
    url: `http://localhost:${PORT}${BASE}`,
    reuseExistingServer: false,
  },
});
