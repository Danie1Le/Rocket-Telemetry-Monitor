import { describe, expect, it } from "vitest";
import { applyEvents } from "../src/alerts";
import type { AlertEvent } from "../src/rules";

const key = { flightId: "20261130T075504Z-1a2b", sensorId: "engine-1.chamber_temp", rule: "threshold" } as const;
const open: AlertEvent = {
  event: "open",
  ...key,
  severity: "critical",
  phase: "ascent",
  openedAt: 1_000,
  peakValue: 4_000,
  detail: "chamber_temp 4000 K above max 3600 K for ascent",
};
const other: AlertEvent = { ...open, rule: "rate_of_change", detail: "chamber_temp rose fast" };

describe("applyEvents", () => {
  it("adds an Alert per open, in event order, keyed like the alerts table", () => {
    const alerts = applyEvents([], [open, other]);
    expect(alerts.map((a) => [a.alertKey, a.closedAt])).toEqual([
      ["1000#engine-1.chamber_temp#threshold", undefined],
      ["1000#engine-1.chamber_temp#rate_of_change", undefined],
    ]);
    expect(alerts[0]).toMatchObject({ severity: "critical", phase: "ascent", peakValue: 4_000, detail: open.detail });
  });

  it("moves the peak and closes only the Alert the event names", () => {
    const alerts = applyEvents(applyEvents([], [open, other]), [
      { event: "peak", ...key, openedAt: 1_000, peakValue: 4_500 },
      { event: "close", ...key, openedAt: 1_000, closedAt: 3_000, peakValue: 4_700 },
    ]);
    expect(alerts.map((a) => [a.rule, a.peakValue, a.closedAt])).toEqual([
      ["threshold", 4_700, 3_000],
      ["rate_of_change", 4_000, undefined],
    ]);
  });

  it("returns the same list when there are no events, and never changes the list it is given", () => {
    const before = applyEvents([], [open]);
    expect(applyEvents(before, [])).toBe(before);
    applyEvents(before, [{ event: "close", ...key, openedAt: 1_000, closedAt: 3_000, peakValue: 4_000 }]);
    expect(before[0].closedAt).toBeUndefined();
  });

  it("ignores a peak or close for an Alert it never saw opened, as the processor does", () => {
    const before = applyEvents([], [open]);
    const after = applyEvents(before, [
      { event: "peak", ...key, rule: "flatline", openedAt: 1_000, peakValue: 5_000 },
      { event: "close", ...key, openedAt: 7_000, closedAt: 8_000, peakValue: 4_000 },
    ]);
    expect(after).toEqual(before);
    expect(applyEvents([], [{ event: "close", ...key, openedAt: 1_000, closedAt: 3_000, peakValue: 4_000 }])).toEqual([]);
  });

  it("keeps an Alert reopened after closing as a second Alert with its own openedAt", () => {
    const alerts = applyEvents([], [
      open,
      { event: "close", ...key, openedAt: 1_000, closedAt: 3_000, peakValue: 4_000 },
      { ...open, openedAt: 9_000 },
    ]);
    expect(alerts.map((a) => [a.openedAt, a.closedAt])).toEqual([
      [1_000, 3_000],
      [9_000, undefined],
    ]);
  });
});
