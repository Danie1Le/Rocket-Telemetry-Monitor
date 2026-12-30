import { expect, test } from "@playwright/test";

declare global {
  interface Window {
    framesRequested: number;
  }
}

const BANNER =
  "Demo: this pipeline runs in your browser, not on AWS. Panels marked RECORDED replay the measured EKS run of 2026-11-30. See the video and RESULTS.md.";

test("a Flight ends with its Alerts, stops redrawing, and flies again", async ({ page }) => {
  await page.clock.install();
  await page.goto("");
  await page.getByRole("button", { name: "4×" }).click();
  const spike = page.getByRole("button", { name: "Spike" });
  await spike.focus();
  await page.clock.runFor(40_000);

  const panel = page.getByRole("region", { name: "Flight complete" });
  await expect(panel.getByRole("listitem")).toHaveText([
    /threshold · engine-1\.chamber_temp\s*opened T\+48\.0 s$/,
    /rate_of_change · engine-1\.chamber_temp\s*opened T\+48\.0 s$/,
    /dropout · engine-1\.tank_pressure\s*opened T\+58\.0 s$/,
  ]);
  await expect(page.locator("#status")).toHaveText("Flight complete. 3 Alerts raised.");
  await expect(spike).toBeFocused();
  await expect(spike).toBeDisabled();
  await page.keyboard.press("Enter");
  await expect(page.locator("#status")).toHaveText("Flight complete. 3 Alerts raised.");

  await page.evaluate(() => {
    const request = window.requestAnimationFrame;
    window.framesRequested = 0;
    window.requestAnimationFrame = (callback) => {
      window.framesRequested++;
      return request(callback);
    };
  });
  const framesIn = async (ms: number) => {
    const before = await page.evaluate(() => window.framesRequested);
    await page.clock.runFor(ms);
    return (await page.evaluate(() => window.framesRequested)) - before;
  };
  expect(await framesIn(1000)).toBe(0);

  await panel.getByRole("button", { name: "Fly again" }).click();
  await expect(panel).toBeHidden();
  await expect(page.getByRole("button", { name: "Restart Flight" })).toBeFocused();
  const flying = await framesIn(1000);
  expect(flying).toBeGreaterThan(50);

  // Restarting mid-Flight replaces the loop, never adds a second one.
  await page.getByRole("button", { name: "Restart Flight" }).click();
  expect(await framesIn(1000)).toBeLessThanOrEqual(flying + 1);
});

test("a link opens the demo with its Fault and speed", async ({ page }) => {
  await page.clock.install();
  await page.goto("?fault=drift&speed=4");
  await expect(page.getByRole("button", { name: "4×" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator("#status")).toHaveText("Injected drift on vibration from T+52.0 s.");
  await page.clock.runFor(10_000);
  await expect(page.locator("#alerts li", { hasText: "drift · engine-1.vibration" })).toBeVisible();
});

test("the built demo works", async ({ page, baseURL }) => {
  const errors: string[] = [];
  const foreign: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  page.on("request", (r) => {
    if (new URL(r.url()).origin !== new URL(baseURL!).origin) foreign.push(r.url());
  });

  await page.goto("");

  const banner = page.locator(".banner");
  await expect(banner).toBeVisible();
  expect((await banner.innerText()).replace(/\s+/g, " ")).toBe(BANNER);
  await expect(banner.getByRole("link", { name: "video" })).toHaveAttribute(
    "href",
    "https://github.com/Danie1Le/Rocket-Telemetry-Monitor/blob/main/docs/img/demo.mp4",
  );
  await expect(banner.getByRole("link", { name: "RESULTS.md" })).toHaveAttribute(
    "href",
    "https://github.com/Danie1Le/Rocket-Telemetry-Monitor/blob/main/RESULTS.md",
  );

  await expect(page.locator("section.recorded .rec")).toHaveCount(3);
  await expect(page.locator("section.recorded .rec .tag")).toHaveText(Array(3).fill(/^RECORDED/));

  await expect(page.locator("section.recorded")).toContainText("spike threshold and rate_of_change");

  // Filled from the config, not typed into the page.
  await expect(page.locator("#rate")).toHaveText("10");
  await expect(page.locator("#automatic")).toHaveText(
    "chamber_temp spike at ascent +8 s, tank_pressure dropout at ascent +18 s",
  );

  await expect(page.locator("#guide")).toHaveText(/^(The sensors are settling|Next: spike on chamber_temp at T\+48\.0 s)/);
  await expect(page.getByRole("link", { name: "Film (60 s)" })).toHaveJSProperty(
    "href",
    `${baseURL}media/telemetry-monitor-film.mp4`,
  );

  // The automatic spike Fault opens an Alert at ascent +8 s; at 4x that is a few seconds of wall time.
  await page.getByRole("button", { name: "4×" }).click();
  // Closed Alerts stay listed, so match the spike (not the later dropout) in any state.
  const spike = page.locator("#alerts li", { hasText: "threshold · engine-1.chamber_temp" });
  await expect(spike).toBeVisible({ timeout: 15_000 });
  await expect(spike).toContainText("above max 3600 K for ascent");

  await page.setViewportSize({ width: 375, height: 812 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  // On a phone the Fault buttons and the latest Alert come before the charts.
  const top = async (selector: string) => (await page.locator(selector).boundingBox())!.y;
  await expect(page.locator("#latest")).toHaveText(/^Latest Alert: /);
  expect(await top("#faults")).toBeLessThan(await top("#latest"));
  expect(await top("#latest")).toBeLessThan(await top("#charts"));

  expect(errors).toEqual([]);
  expect(foreign).toEqual([]);
});
