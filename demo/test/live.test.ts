import { describe, expect, it } from "vitest";
import { advance, ASCENT, AUTOMATIC_FAULTS, FAULT_BUTTONS, inject, restart, startLive, type Live } from "../src/live";
import { expectValid } from "./contracts";
import { START } from "./flights";

const MS = START * 1000;

/** [rule, sensorId, openedAt, closedAt] of each Alert, as flight seconds from START. */
const summary = (live: Live) =>
  live.alerts.map((a) => [
    a.rule,
    a.sensorId,
    (a.openedAt - MS) / 1000,
    a.closedAt === undefined ? null : (a.closedAt - MS) / 1000,
  ]);

/** Advances to `seconds` of flight time from START, at 1x. */
function at(live: Live, seconds: number): Live {
  advance(live, seconds * 1000 - live.time);
  return live;
}

describe("a live Flight", () => {
  it("starts at the beginning of ascent with no Batches or Alerts", () => {
    const live = startLive(START, "seed-1");
    expect(ASCENT).toBe(40);
    expect(live.time).toBe(40_000);
    expect(live.speed).toBe(1);
    expect(live.batches).toEqual([]);
    expect(live.alerts).toEqual([]);
  });

  it("makes each second's Batch when the second begins, and shows only its Readings so far", () => {
    const live = at(startLive(START, "seed-1"), 41.25);
    expect(live.batches.map((b) => b.second - START)).toEqual([40, 41]);
    expect(live.batches.map((b) => b.phase)).toEqual(["ascent", "ascent"]);
  });

  it("opens the spike's threshold and rate_of_change Alerts once ascent +8 s is complete, and closes them 2 s later", () => {
    const live = at(startLive(START, "seed-1"), 48.999);
    expect(live.alerts).toEqual([]);

    at(live, 49);
    expect(summary(live)).toEqual([
      ["threshold", "engine-1.chamber_temp", 48, null],
      ["rate_of_change", "engine-1.chamber_temp", 48, null],
    ]);
    expect(live.alerts.map((a) => a.severity)).toEqual(["critical", "critical"]);
    expect(live.alerts[0].peakValue).toBeGreaterThan(4500);

    at(live, 50.999);
    expect(live.alerts.every((a) => a.closedAt === undefined)).toBe(true);
    at(live, 51);
    // The fall back at 50.0 s is itself too fast, so rate_of_change is normal from the next reading,
    // and has been for a second (normalSeconds) only one Batch later.
    expect(summary(live)).toEqual([
      ["threshold", "engine-1.chamber_temp", 48, 50],
      ["rate_of_change", "engine-1.chamber_temp", 48, null],
    ]);
    at(live, 52);
    expect(summary(live)[1]).toEqual(["rate_of_change", "engine-1.chamber_temp", 48, 50.1]);
  });

  it("opens the tank_pressure dropout Alert 3 s into the dropout at ascent +18 s, and closes it when the sensor returns", () => {
    const live = at(startLive(START, "seed-1"), 60.999);
    expect(live.alerts.filter((a) => a.rule === "dropout")).toEqual([]);

    at(live, 61);
    expect(summary(live).slice(2)).toEqual([["dropout", "engine-1.tank_pressure", 58, null]]);
    expect(live.alerts[2].peakValue).toBeNull();
    expect(live.batches.at(-1)!.readings.some((r) => r.sensorId === "engine-1.tank_pressure")).toBe(false);

    at(live, 64);
    expect(summary(live).slice(2)).toEqual([["dropout", "engine-1.tank_pressure", 58, 63]]);
  });

  it("raises only the two automatic Faults' Alerts over a whole Flight", () => {
    const live = at(startLive(START, "seed-1"), 1000);
    expect(summary(live)).toEqual([
      ["threshold", "engine-1.chamber_temp", 48, 50],
      ["rate_of_change", "engine-1.chamber_temp", 48, 50.1],
      ["dropout", "engine-1.tank_pressure", 58, 63],
    ]);
  });

  it("stops at engine cutoff's end, with every Batch made and evaluated", () => {
    const live = at(startLive(START, "seed-1"), 1000);
    expect(live.time).toBe(180_000);
    expect(live.batches.map((b) => b.second - START)).toEqual(Array.from({ length: 140 }, (_, i) => 40 + i));
    expect(live.detected).toBe(140);
  });

  it("detects every Batch exactly once when stepped in frames with a speed switch mid-second", () => {
    const jump = at(startLive(START, "seed-1"), 1000);
    const live = startLive(START, "seed-1");
    for (let wall = 0; live.time < 180_000; wall += 1000 / 60) {
      if (wall >= 5_250) live.speed = 4;
      advance(live, 1000 / 60);
    }
    expect(live.detected).toBe(live.batches.length);
    expect(live.batches).toHaveLength(140);
    expect(summary(live)).toEqual(summary(jump));
    expect(live.alerts).toEqual(jump.alerts);
  });

  it("runs flight time at the chosen speed", () => {
    const live = startLive(START, "seed-1");
    advance(live, 1000);
    expect(live.time).toBe(41_000);
    live.speed = 4;
    advance(live, 2000);
    expect(live.time).toBe(49_000);
    expect(summary(live).map(([rule]) => rule)).toEqual(["threshold", "rate_of_change"]);
  });

  it("never runs flight time backwards", () => {
    const live = at(startLive(START, "seed-1"), 45);
    advance(live, -3000);
    expect(live.time).toBe(45_000);
    expect(live.batches).toHaveLength(6);
  });

  it("gives the same Readings for the same seed and start", () => {
    const a = at(startLive(START, "seed-1"), 50);
    const b = at(startLive(START, "seed-1"), 50);
    expect(b.batches).toStrictEqual(a.batches);
    expect(at(startLive(START, "seed-2"), 50).batches[0].readings[0].value).not.toBe(a.batches[0].readings[0].value);
  });
});

describe("Fault buttons", () => {
  it.each([
    ["spike", "spike", "chamber_temp", 2, ["threshold", "rate_of_change"]],
    ["dropout", "dropout", "tank_pressure", 5, ["dropout"]],
    ["stuck", "stuck_value", "fuel_flow", 10, ["flatline"]],
    ["drift", "slow_drift", "vibration", 30, ["drift"]],
  ] as const)("%s injects the %s scenario's Fault from the next second, and its Rules fire", (button, kind, sensor, duration, rules) => {
    // After both automatic Faults have closed, and past every Rule's grace.
    const live = at(startLive(START, "seed-1"), 70.4);
    const fault = inject(live, button);
    expect(fault).toEqual({ kind, engine: 1, sensor, startSecond: 71, durationSeconds: duration });
    expect(live.faults.at(-1)).toBe(fault);

    at(live, 71 + duration + 20);
    const added = live.alerts.slice(3);
    expect(added.map((a) => [a.rule, a.sensorId])).toEqual(rules.map((rule) => [rule, `engine-1.${sensor}`]));
    expect(added.every((a) => a.openedAt >= (START + 71) * 1000 && a.closedAt !== undefined)).toBe(true);
  });

  it("starts a Fault at the next second when pressed on a second's boundary", () => {
    const live = at(startLive(START, "seed-1"), 70);
    expect(inject(live, "spike").startSecond).toBe(71);
  });

  it("adds one Fault per press, so presses in the same second stack", () => {
    const live = at(startLive(START, "seed-1"), 70.2);
    inject(live, "spike");
    inject(live, "spike");
    at(live, 72);
    const values = live.batches.at(-1)!.readings.filter((r) => r.sensorId === "engine-1.chamber_temp").map((r) => r.value);
    // Each spike adds max - min + maxRatePerSec = 1400 K to an ascent reading of 3300 +- 30 K.
    expect(values.every((v) => v > 3270 + 2 * 1400)).toBe(true);
    expect(live.faults).toHaveLength(4);
  });

  it("changes nothing once the Flight is over", () => {
    const live = at(startLive(START, "seed-1"), 1000);
    expect(inject(live, "spike").startSecond).toBe(181);
    advance(live, 5000);
    expect(live.alerts).toHaveLength(3);
  });
});

describe("restart", () => {
  it("starts a new Flight at ascent with only the automatic Faults, keeping the speed", () => {
    const live = startLive(START, "seed-1");
    live.speed = 4;
    inject(live, "drift");
    at(live, 100);
    const old = live.flight.flightId;

    restart(live, START + 600);

    expect(live.flight.start).toBe(START + 600);
    expect(live.flight.flightId).not.toBe(old);
    expect(live.time).toBe(40_000);
    expect(live.speed).toBe(4);
    expect(live.batches).toEqual([]);
    expect(live.alerts).toEqual([]);
    expect(live.faults.map((f) => [f.kind, f.startSecond])).toEqual([
      ["spike", 48],
      ["dropout", 58],
    ]);
    advance(live, 2250);
    expect(live.alerts.map((a) => a.rule)).toEqual(["threshold", "rate_of_change"]);
  });
});

describe("the live path against the contracts", () => {
  // TypeScript simulator -> applyFaults -> detect -> applyEvents, with every Fault button pressed.
  const live = at(startLive(START, "seed-1"), 70.4);
  for (const button of FAULT_BUTTONS) inject(live, button);
  at(live, 1000);

  it("makes Batches that match http-batch.schema.json, faulted ones included", () => {
    expect(live.batches).toHaveLength(140);
    for (const batch of live.batches) expectValid("http-batch.schema.json", batch);
  });

  it("makes Alerts that match alert.schema.json once stored with their ttl", () => {
    // Not vacuous: each automatic Fault and each button raised at least one Alert.
    expect(live.alerts.length).toBeGreaterThanOrEqual(AUTOMATIC_FAULTS.length + FAULT_BUTTONS.length);
    for (const alert of live.alerts) {
      expectValid("alert.schema.json", { ...alert, ttl: Math.floor(alert.openedAt / 1000) + 7 * 86400 });
    }
  });
});
