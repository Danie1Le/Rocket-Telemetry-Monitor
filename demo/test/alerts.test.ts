import { describe, expect, it } from "vitest";
import { alertLines, announcements, applyEvents, latestLine, raised, type Alert } from "../src/alerts";
import { sensors } from "../src/config";
import { advance, FAULT_BUTTONS, inject, startLive } from "../src/live";
import type { AlertEvent } from "../src/rules";
import { START as FLIGHT_START } from "./flights";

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

describe("alertLines", () => {
  it("shows why the Rule fired, then the peak with its unit", () => {
    expect(alertLines({ ...alert, peakValue: 4726.4 }, START, "K")).toEqual([
      "chamber_temp 4000 K above max 3600 K for ascent",
      "peak 4,726 K · opened T+48.0 s, in your browser",
    ]);
  });

  it("shows the closing time once closed", () => {
    expect(alertLines({ ...alert, closedAt: START + 50_000 }, START, "K")[1]).toContain(
      "opened T+48.0 s · closed T+50.0 s, in your browser",
    );
  });

  it("shows no peak for a dropout, which has none", () => {
    const dropout = { ...alert, peakValue: null, detail: "tank_pressure missing for 3 s in ascent" };
    expect(alertLines(dropout, START, "kPa")).toEqual([
      "tank_pressure missing for 3 s in ascent",
      "opened T+48.0 s, in your browser",
    ]);
  });

  // The limits are sensors.yaml's for ascent; the measured values vary with the Flight.
  it.each([
    ["threshold", /^chamber_temp 4\d{3}(\.\d+)? K above max 3600 K for ascent$/, /^peak 4,\d{3} K · /],
    ["rate_of_change", /^chamber_temp rose 1\d{4}(\.\d)? K\/s, above max 900 K\/s for ascent$/, /^peak 4,\d{3} K · /],
    ["dropout", /^tank_pressure missing for 3 s in ascent$/, /^opened /],
    ["flatline", /^fuel_flow unchanged at 250 kg\/s over 5 s for ascent$/, /^peak 250 kg\/s · /],
    [
      "drift",
      /^vibration mean [34]\.\d+ g over 10 s is [01]\.\d+ g from nominal 3 g, above tolerance 0\.6 g for ascent$/,
      /^peak \d\.\d+ g · /,
    ],
  ] as const)("says why %s fired, in the Rule's own words", (rule, why, record) => {
    const live = startLive(FLIGHT_START, "seed-1");
    advance(live, 30_000);
    for (const button of FAULT_BUTTONS) inject(live, button);
    advance(live, 40_000);
    const raised = live.alerts.find((a) => a.rule === rule)!;
    const { unit } = sensors.sensorTypes[raised.sensorId.slice("engine-1.".length)];
    const lines = alertLines(raised, FLIGHT_START * 1000, unit);
    expect(lines[0]).toMatch(why);
    expect(lines[1]).toMatch(record);
  });
});

describe("latestLine", () => {
  it("names the last Alert to open and its state, or says there is none", () => {
    const latest = { ...alert, sensorId: "engine-1.vibration", rule: "drift" } as const;
    expect(latestLine([])).toBe("No Alerts yet.");
    expect(latestLine([alert, latest])).toBe("Latest Alert: drift on vibration, open");
    expect(latestLine([alert, { ...latest, closedAt: START + 50_000 }])).toBe("Latest Alert: drift on vibration, closed");
  });
});

describe("raised", () => {
  it("lists every Alert once, those of one Rule on one sensor together with their opening times", () => {
    const again = { ...alert, openedAt: START + 90_000 };
    const drift = { ...alert, rule: "drift", sensorId: "engine-1.vibration", openedAt: START + 60_000 } as const;
    const elsewhere = { ...drift, sensorId: "engine-1.fuel_flow", openedAt: START + 95_000 };
    expect(raised([alert, drift, again, elsewhere], START)).toEqual([
      { alert, times: "T+48.0 s, T+90.0 s" },
      { alert: drift, times: "T+60.0 s" },
      { alert: elsewhere, times: "T+95.0 s" },
    ]);
  });

  it("is empty for a Flight that raised none", () => {
    expect(raised([], START)).toEqual([]);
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
