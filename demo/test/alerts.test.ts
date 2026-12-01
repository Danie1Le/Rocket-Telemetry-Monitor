import { describe, expect, it } from "vitest";
import { alertSummary, announcements, applyEvents, type Alert } from "../src/alerts";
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

const START = 1_000_000;
const { event: _event, ...fields } = { ...open, openedAt: START + 48_000 };
const alert: Alert = { ...fields, alertKey: "k" };

describe("alertSummary", () => {
  it("shows the peak with its unit", () => {
    expect(alertSummary({ ...alert, peakValue: 4726.4 }, START, "K")).toBe(
      "peak 4,726 K · opened T+48.0 s, in your browser",
    );
  });

  it("shows the closing time once closed", () => {
    expect(alertSummary({ ...alert, closedAt: START + 50_000 }, START, "K")).toContain(
      "opened T+48.0 s · closed T+50.0 s, in your browser",
    );
  });

  it("shows the detail for a dropout, which has no peak", () => {
    const dropout = { ...alert, peakValue: null, detail: "tank_pressure missing for 3 s in ascent" };
    expect(alertSummary(dropout, START, "bar")).toBe(
      "tank_pressure missing for 3 s in ascent · opened T+48.0 s, in your browser",
    );
  });
});

describe("announcements", () => {
  const closed = { ...alert, closedAt: START + 50_000 };

  it("announces an Alert when it opens and when it closes", () => {
    expect(announcements([], [alert])).toEqual(["critical threshold Alert opened on engine-1.chamber_temp"]);
    expect(announcements([alert], [closed])).toEqual(["critical threshold Alert closed on engine-1.chamber_temp"]);
  });

  it("says nothing when only a peak moves or nothing changes", () => {
    expect(announcements([alert], [{ ...alert, peakValue: 4_729 }])).toEqual([]);
    expect(announcements([closed], [{ ...closed, peakValue: 4_800 }])).toEqual([]);
    expect(announcements([alert], [alert])).toEqual([]);
  });
});
