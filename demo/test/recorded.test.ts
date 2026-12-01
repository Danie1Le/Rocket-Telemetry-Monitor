import { describe, expect, it } from "vitest";
import run from "virtual:recorded-run";
import results from "../../RESULTS.md?raw";
import chaos from "../../results/2026-11-30/chaos-081036.json";
import detection from "../../results/2026-11-30/detection-092734.json";
import sustained from "../../results/2026-11-30/sustained-075504.json";
import { scenarios } from "../src/config";
import { chaosFigures, detectionFigures, sustainedFigures } from "../src/recorded";

/** RESULTS.md's row with this anchor, without code backticks (the page shows plain text). */
const row = (id: string) => results.split("\n").find((line) => line.includes(`<a id="${id}">`))!.replaceAll("`", "");

describe("Sustained figures", () => {
  it("are the eks-throughput row's, word for word", () => {
    const figures = sustainedFigures(run.sustained);
    expect(figures).toEqual(["2,000 readings/s", "p95 11.27 ms", "0 failed", "0 dropped"]);
    // The row puts the readings/s unit in its first column: "Sustained readings/s ... | 2,000 (40 batches/s)".
    const [readings, ...rest] = figures;
    expect(row("eks-throughput")).toContain(`readings/s and p95 (10 min) | ${readings.split(" ")[0]} (`);
    for (const figure of rest) expect(row("eks-throughput")).toContain(figure);
  });

  it("chart every queue and Ready-replica sample, in seconds from the start", () => {
    expect(run.sustained.samples).toHaveLength(sustained.timeline.length);
    expect(run.sustained.samples[0]).toEqual({ t: 8.7, queue: 0, ready: 1 });
    expect(Math.max(...run.sustained.samples.map((s) => s.queue))).toBe(1_237);
    expect(run.sustained.loadEnd).toBe(597.8);
  });
});

describe("Chaos figures", () => {
  it("are the eks-chaos row's, word for word", () => {
    const figures = chaosFigures(run.chaos);
    expect(figures).toEqual([
      "15,005 / 15,005 stored readings items",
      "20 / 20 alerts",
      "none missing or extra",
      "21 processor pods force-deleted",
    ]);
    for (const figure of figures) expect(row("eks-chaos")).toContain(figure);
  });

  it("count what is missing or extra when the stored alerts differ", () => {
    expect(chaosFigures({ ...run.chaos, missingAlerts: 2, extraAlerts: 1 })[2]).toBe("2 missing, 1 extra");
  });

  it("put each force-deletion on the run's timeline, in order", () => {
    expect(run.chaos.kills).toHaveLength(21);
    expect(run.chaos.kills[0]).toBe(14);
    expect(run.chaos.kills.at(-1)).toBe(298);
    expect(run.chaos.kills).toEqual([...run.chaos.kills].sort((a, b) => a - b));
  });
});

describe("Detection figures", () => {
  const figures = detectionFigures(run.detection);

  it("are the median and max of every run, as the run's own summary rounds them", () => {
    for (const s of detection.summary) {
      const fault = run.detection.faults.find((f) => f.fault === s.scenario)!;
      expect(fault.rules).toContain(s.rule);
      expect(fault).toMatchObject({ runs: s.runs, openedMedian: s.openedMedian, openedMax: s.openedMax });
      expect(fault).toMatchObject({ appearedMedian: s.appearedMedian, appearedMax: s.appearedMax });
    }
  });

  it("are the eks-detection row's, word for word, Fault by Fault", () => {
    expect(figures.map((f) => [f.fault, f.opened, f.appeared])).toEqual([
      ["spike", "0.0 s / 0.0 s", "0.4 s / 1.1 s"],
      ["dropout", "0.0 s / 0.0 s", "2.3 s / 2.9 s"],
      ["stuck", "0.0 s / 0.0 s", "5.9 s / 6.1 s"],
      ["drift", "8.0 s / 8.0 s", "13.6 s / 14.0 s"],
    ]);
    for (const f of figures) expect(row("eks-detection")).toContain(`${f.opened}, in GET /alerts ${f.appeared}`);
  });

  it("name the spike's Rules as RESULTS.md does, in the processor's order", () => {
    expect(figures[0].rules).toBe("threshold and rate_of_change");
    expect(row("eks-detection")).toContain(`(${figures[0].rules})`);
    expect(figures.slice(1).map((f) => f.rules)).toEqual(["dropout", "flatline", "drift"]);
  });

  it("carry each Fault's own GET /alerts median and max, found by name", () => {
    for (const f of run.detection.faults) {
      const figure = figures.find((x) => x.fault === f.fault)!;
      expect([figure.appearedMedian, figure.appearedMax]).toEqual([f.appearedMedian, f.appearedMax]);
    }
  });

  it("show stuck as 9 of 10 runs and the rest as all 10", () => {
    expect(figures.map((f) => f.runs)).toEqual(["10 runs", "10 runs", "9 of 10 runs", "10 runs"]);
    expect(row("eks-detection")).toContain("Stuck (9 of 10 runs");
  });
});

describe("the shipped Recorded run", () => {
  /** Every string anywhere in `value`, however deeply nested. */
  const stringsIn = (value: unknown): string[] =>
    typeof value === "string" ? [value] : value && typeof value === "object" ? Object.values(value).flatMap(stringsIn) : [];

  // The results files hold hostnames, URLs and pod names, in whole or in part, in any case. An allowlist
  // catches every such leak; a denylist of the known values misses a hostname without its domain.
  const allowed = new Set([...Object.keys(scenarios), "threshold", "rate_of_change", "drift", "flatline", "dropout"]);

  it("holds only Fault and Rule names as text", () => {
    const strings = stringsIn(run);
    expect(strings.length).toBeGreaterThan(0);
    expect(strings.filter((s) => !allowed.has(s))).toEqual([]);
  });
});
