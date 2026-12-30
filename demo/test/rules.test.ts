// Port of processor/tests/test_rules.py: every test there has a counterpart here, with the same
// series and expected values, so the TypeScript Rules are held to the Python suite's coverage.
import { describe, expect, it } from "vitest";
import { scenarios, sensors, type Limits, type PhaseName } from "../src/config";
import { drift, dropout, flatline, rateOfChange, threshold, type AlertEvent, type Context, type Point, type Rule, type RuleState } from "../src/rules";
import { expectValid, storedAlerts } from "./contracts";

const FLIGHT_ID = "20261109T140300Z-7f3a";
/** Epoch second of the first reading in a runRule series. */
const SECOND = 1794233041;
/** ts of the first reading in a runRule series. */
const MS = SECOND * 1000;
const ASCENT = sensors.sensorTypes.chamber_temp.phases.ascent;
const ctxAt = (
  phase: PhaseName = "ascent",
  secondsInPhase = 10,
  second = SECOND,
  sensorId = "engine-1.chamber_temp",
  corrupt = 0,
): Context => ({ flightId: FLIGHT_ID, sensorId, phase, secondsInPhase, second, corrupt });
const CTX = ctxAt();

/** State goes through JSON between calls, as it does through Valkey in the processor. */
const roundTrip = (state: RuleState): RuleState => JSON.parse(JSON.stringify(state));

/** Calls a Rule once per [readings, ctx], starting from {}, and returns all its events. */
function feed(rule: Rule, calls: [Point[], Context][], config = sensors): AlertEvent[] {
  let state: RuleState = {};
  const events: AlertEvent[] = [];
  for (const [readings, ctx] of calls) {
    const [next, raised] = rule(config, roundTrip(state), readings, ctx);
    state = next;
    events.push(...raised);
  }
  return events;
}

/**
 * Feeds a fixed series to a Rule at rateHz, one call per second, and returns its events.
 * deliveries > 1 redelivers every second that many times in a row.
 */
function runRule(
  rule: Rule,
  values: number[],
  sensorId = "engine-1.chamber_temp",
  phase: PhaseName = "ascent",
  secondsInPhase = 10,
  deliveries = 1,
): AlertEvent[] {
  const hz = sensors.rateHz;
  const calls = Array.from({ length: Math.ceil(values.length / hz) }, (_, n): [Point[], Context][] => {
    const second = SECOND + n;
    const readings = values
      .slice(n * hz, n * hz + hz)
      .map((value, j) => ({ ts: second * 1000 + Math.floor((j * 1000) / hz), value }));
    return Array(deliveries).fill([readings, ctxAt(phase, secondsInPhase + n, second, sensorId)]);
  });
  return feed(rule, calls.flat());
}

/** Normal readings at the edge of noise, alternating, so consecutive readings move as fast as noise ever moves them. */
const normal = (lim: Limits, seconds: number): number[] =>
  Array.from({ length: seconds * 10 }, (_, i) => lim.nominal + lim.noise * (-1) ** i);

/** 10 readings of `value` in second SECOND + n. */
const steady = (n: number, value: number): Point[] =>
  Array.from({ length: 10 }, (_, j) => ({ ts: MS + n * 1000 + j * 100, value }));

/** Builds the stored Alert from its open and close events and checks it against contracts/alert.schema.json. */
function validateAlert(opened: AlertEvent, closed: AlertEvent): void {
  if (opened.event !== "open" || closed.event !== "close") throw new Error("need an open and a close");
  for (const alert of storedAlerts([opened, closed])) expectValid("alert.schema.json", alert);
}

/** [event, openedAt, closedAt] of each event. */
const summary = (events: AlertEvent[]) =>
  events.map((e) => [e.event, e.openedAt, e.event === "close" ? e.closedAt : undefined]);

/** 2 s of normal readings with the simulator's spike Fault applied: value + max - min + maxRatePerSec. */
const spikeOf = (lim: Limits) => normal(lim, 2).map((v) => v + lim.max - lim.min + lim.maxRatePerSec);

const VALUE_RULES = { threshold, rate_of_change: rateOfChange, drift, flatline };

describe.each(Object.entries(VALUE_RULES))("%s", (_, rule) => {
  // Every sensor and Phase, like the Python suite's parametrisation.
  it.each(
    Object.entries(sensors.sensorTypes).flatMap(([sensor, spec]) =>
      Object.keys(spec.phases).map((phase) => [sensor, phase as PhaseName] as const),
    ),
  )("stays quiet on a normal %s series in %s", (sensor, phase) => {
    const lim = sensors.sensorTypes[sensor].phases[phase];
    expect(runRule(rule, normal(lim, 10), `engine-1.${sensor}`, phase)).toEqual([]);
  });
});

describe("threshold and rate_of_change", () => {
  it.each([
    [threshold, "threshold", MS + 4000],
    // The jump back down is itself too fast; the next reading is normal.
    [rateOfChange, "rate_of_change", MS + 4100],
  ])("open one Alert on a spike, track its peak and close (%#)", (rule, name, closedAt) => {
    const spike = spikeOf(ASCENT);
    const [opened, closed] = runRule(rule, [...normal(ASCENT, 2), ...spike, ...normal(ASCENT, 2)]);

    expect(opened.event).toBe("open");
    expect(opened.openedAt).toBe(MS + 2000);
    expect(closed).toEqual({
      event: "close",
      flightId: FLIGHT_ID,
      sensorId: "engine-1.chamber_temp",
      rule: name,
      openedAt: MS + 2000,
      closedAt,
      peakValue: Math.max(...spike),
    });
  });

  it.each([
    [threshold, [MS + 5000]],
    [rateOfChange, []],
  ])("open no Alert within grace after a Phase change (%#)", (rule, openedAt) => {
    // Jumps above max 2 s into the Phase and stays there; grace is 5 s for both Rules.
    const events = runRule(rule, [...Array(20).fill(3300), ...Array(60).fill(3700)], undefined, undefined, 0);
    expect(events.filter((e) => e.event === "open").map((e) => e.openedAt)).toEqual(openedAt);
  });

  it.each([threshold, rateOfChange])("keep a JSON round-trippable state (%#)", (rule) => {
    const [state, [opened]] = rule(sensors, {}, [{ ts: MS, value: 3300 }, { ts: MS + 100, value: 4700 }], CTX);
    expect(roundTrip(state)).toEqual(state);
    expect(state.openedAt).toBe(opened.openedAt);
  });
});

/** One call per [n, Phase, seconds in Phase, values] at 10 Hz from second SECOND + n. */
const runSeconds = (rule: Rule, seconds: [number, PhaseName, number, number[]][]) =>
  feed(
    rule,
    seconds.map(([n, phase, into, values]) => [
      values.map((value, j) => ({ ts: MS + n * 1000 + j * 100, value })),
      ctxAt(phase, into, SECOND + n),
    ]),
  );
const times = (count: number, value: number): number[] => Array(count).fill(value);

// The second number: rate_of_change is normal one reading later, as the fall back is itself too fast.
describe.each([
  ["threshold", threshold, 0],
  ["rate_of_change", rateOfChange, 1],
] as const)("%s closes after normalSeconds", (_, rule, later) => {
  it("is one Alert when a value hovers at its limit", () => {
    // Crosses max 3600 K, too fast each time, and is never normal for a whole second.
    const hover = [3700, 3550, 3550, 3550, 3700, 3550, 3550, 3550, 3550, 3550];
    const events = runRule(rule, [...times(10, 3300), ...hover, ...hover, ...hover, ...times(20, 3550)]);

    expect(summary(events)).toEqual([
      ["open", MS + 1000, undefined],
      ["close", MS + 1000, MS + 3500 + later * 100],
    ]);
    expect(events[1].peakValue).toBe(3700);
  });

  it.each([
    [9, ["open"]],
    [10, ["open", "close", "open"]],
  ])("counts %d normal readings in a row", (count, expected) => {
    const events = runRule(rule, [...times(10, 3300), ...times(10, 4000), ...times(count + later, 3300), 4000]);
    expect(events.map((e) => e.event)).toEqual(expected);
  });

  it.each([1, 2])("runs across Batches, each delivered %d times", (deliveries) => {
    const values = [...times(10, 3300), ...times(5, 4000), ...times(15, 3300)];
    expect(summary(runRule(rule, values, undefined, undefined, undefined, deliveries))).toEqual([
      ["open", MS + 1000, undefined],
      ["close", MS + 1000, MS + 1500 + later * 100],
    ]);
  });

  it("ends the wait at a Phase change, keeping the new Phase's ramp out of the peak", () => {
    const ramp = Array.from({ length: 30 }, (_, i) => 3300 - 90 * i);
    const events = runSeconds(rule, [
      [0, "ascent", 118, times(10, 3300)],
      [1, "ascent", 119, [...times(5, 4000), ...times(5, 3300)]],
      ...[0, 1, 2].map((n): [number, PhaseName, number, number[]] => [2 + n, "engine_cutoff", n, ramp.slice(n * 10, n * 10 + 10)]),
    ]);

    expect(summary(events)).toEqual([
      ["open", MS + 1000, undefined],
      ["close", MS + 1000, MS + 1500 + later * 100],
    ]);
    expect(events[1].peakValue).toBe(4000);
  });
});

describe("threshold", () => {
  it("measures the wait in reading time, not in readings", () => {
    const closeOf = (normalTs: number[]) => {
      const [state] = threshold(sensors, {}, [{ ts: MS, value: 4000 }], CTX);
      return summary(threshold(sensors, state, normalTs.map((ts) => ({ ts: MS + ts, value: 3300 })), CTX)[1]);
    };
    expect(closeOf([100, 1100])).toEqual([["close", MS, MS + 100]]);
    expect(closeOf(Array.from({ length: 10 }, (_, i) => 100 + i * 50))).toEqual([]);
  });

  it.each([1, 3, 7, 10])("waits one second of readings at %d Hz", (rateHz) => {
    const config = { ...sensors, rateHz };
    const readings = Array.from({ length: rateHz }, (_, j) => ({ ts: MS + 1000 + Math.floor((j * 1000) / rateHz), value: 3300 }));
    const [open] = threshold(config, {}, [{ ts: MS, value: 4000 }], CTX);

    const [waiting, early] = threshold(config, open, readings.slice(0, -1), CTX);
    expect(early).toEqual([]);
    expect(summary(threshold(config, waiting, readings.slice(-1), CTX)[1])).toEqual([["close", MS, MS + 1000]]);
  });

  it.each([
    [3300, [["open", MS, undefined], ["close", MS, MS + 500]]],
    [4000, [["open", MS, undefined]]],
  ])("neither ends nor restarts the wait on missing seconds before %d", (value, expected) => {
    const events = runSeconds(threshold, [
      [0, "ascent", 10, [...times(5, 4000), ...times(5, 3300)]],
      [3, "ascent", 13, [value]],
    ]);
    expect(summary(events)).toEqual(expected);
  });

  it("waits in the new Phase when still abnormal at the Phase change", () => {
    const events = runSeconds(threshold, [
      [0, "pre_launch", 29, times(10, 320)],
      [1, "ignition", 0, [...times(5, 320), ...times(5, 2800)]],
      [2, "ignition", 1, times(5, 2800)],
    ]);
    expect(summary(events)).toEqual([
      ["open", MS, undefined],
      ["close", MS, MS + 1500],
    ]);
  });

  it("stays open when the Flight ends during the wait", () => {
    expect(summary(runSeconds(threshold, [[0, "engine_cutoff", 19, [1000, ...times(9, 600)]]]))).toEqual([
      ["open", MS, undefined],
    ]);
  });

  it("waits for an Alert opened without a run, and restarts a run that ends before the last reading", () => {
    // The states a processor from before normalSeconds leaves behind in a rollout.
    const open: RuleState = { lastTs: MS + 900, lastValue: 4000, lastInGrace: false, openedAt: MS, peakValue: 4000, nominal: 3300 };
    for (const old of [open, { ...open, normalRun: [MS - 1000, MS - 600] as [number, number] }]) {
      const [waiting, early] = threshold(sensors, old, steady(1, 3300).slice(0, 9), CTX);
      expect(early).toEqual([]);
      expect(summary(threshold(sensors, waiting, steady(1, 3300).slice(9), CTX)[1])).toEqual([["close", MS, MS + 1000]]);
    }
  });

  it("below min matches the Alert contract", () => {
    const low = [3050, 2900, 3000, ...Array(7).fill(3050)];
    const [opened, , closed] = runRule(threshold, [...Array(10).fill(3300), ...low, ...Array(10).fill(3300)]);

    expect(opened.event === "open" && opened.detail).toBe("chamber_temp 3050 K below min 3100 K for ascent");
    expect(closed.peakValue).toBe(2900);
    expect(closed.event === "close" && closed.closedAt).toBe(MS + 2000);
    validateAlert(opened, closed);
  });

  // Expected details are Python's f"{value:g}" of the same numbers.
  it.each([
    [3600.125, "chamber_temp 3600.12 K above max 3600 K"], // an exact tie rounds to even
    [3600.375, "chamber_temp 3600.38 K above max 3600 K"],
    [1234567, "chamber_temp 1.23457e+06 K above max 3600 K"],
    [9999995, "chamber_temp 1e+07 K above max 3600 K"],
    [100000.5, "chamber_temp 100000 K above max 3600 K"],
    [999999.5, "chamber_temp 1e+06 K above max 3600 K"],
  ])("formats %d in its detail like Python's :g", (value, detail) => {
    const [, [opened]] = threshold(sensors, {}, [{ ts: MS, value }], CTX);
    expect(opened.event === "open" && opened.detail).toBe(`${detail} for ascent`);
  });

  it.each([
    [-0.0001, "-0.0001"],
    [-0.00001, "-1e-05"],
    [-0.00001234565, "-1.23456e-05"],
  ])("formats small value %d in its detail like Python's :g", (value, shown) => {
    const ctx = ctxAt("pre_launch", 10, SECOND, "engine-1.vibration");
    const [, [opened]] = threshold(sensors, {}, [{ ts: MS, value }], ctx);
    expect(opened.event === "open" && opened.detail).toBe(`vibration ${shown} g below min 0 g for pre_launch`);
  });

  it("reports the peak once per call while open, and not with a close", () => {
    const rising = [3700, 3800, 3900, ...Array(7).fill(3700)];
    const peakThenClose = [4000, ...Array(19).fill(3300)];

    const events = runRule(threshold, [...Array(10).fill(3300), ...rising, ...peakThenClose]);

    expect(events.map((e) => [e.event, e.peakValue])).toEqual([
      ["open", 3700],
      ["peak", 3900],
      ["peak", 4000],
      ["close", 4000],
    ]);
    expect(events[1]).toEqual({
      event: "peak",
      flightId: FLIGHT_ID,
      sensorId: "engine-1.chamber_temp",
      rule: "threshold",
      openedAt: MS + 1000,
      peakValue: 3900,
    });
  });

  it.each([
    [
      "redelivered offending second",
      [[0, 3700], [1, 3300], [0, 3700], [2, 3700]],
      [["open", MS, undefined], ["close", MS, MS + 1000], ["open", MS + 2000, undefined]],
    ],
    [
      "late normal second",
      [[0, 3700], [2, 3700], [1, 3300], [3, 3300]],
      [["open", MS, undefined], ["close", MS, MS + 3000]],
    ],
  ])("skips seconds at or before the last reading: %s", (_, seconds, expected) => {
    expect(summary(feed(threshold, seconds.map(([n, value]) => [steady(n, value), CTX])))).toEqual(expected);
  });

  it("measures the peak against the opening Phase's nominal", () => {
    const [state] = threshold(sensors, {}, steady(0, 320), ctxAt("pre_launch"));

    // Ignition's ramp starts at pre_launch values, outside ignition's limits.
    const [next, events] = threshold(sensors, state, steady(1, 290), ctxAt("ignition", 0));
    expect(events).toEqual([]);
    const [, [closed]] = threshold(sensors, next, steady(2, 2800), ctxAt("ignition", 0));

    expect(closed.peakValue).toBe(320);
  });

  it("takes readings within a second in ts order", () => {
    const [, [opened]] = threshold(sensors, {}, [{ ts: MS + 100, value: 4000 }, { ts: MS, value: 4100 }], CTX);
    expect([opened.openedAt, opened.peakValue]).toEqual([MS, 4100]);
  });

  it("does not change the state it is given", () => {
    const state: RuleState = { lastTs: MS - 100, lastValue: 3300, lastInGrace: false };
    const before = structuredClone(state);
    threshold(sensors, state, steady(0, 3700), CTX);
    expect(state).toEqual(before);
  });
});

describe("rate_of_change", () => {
  it.each([
    [3500, "rose"],
    [3100, "fell"],
  ])("compares across seconds, and a step to %d inside the limits closes", (step, moved) => {
    const [opened, closed] = runRule(rateOfChange, [...Array(10).fill(3300), ...Array(20).fill(step)]);

    expect(opened.openedAt).toBe(MS + 1000); // first reading of the second second
    expect(opened.event === "open" && opened.detail).toBe(`chamber_temp ${moved} 2000 K/s, above max 900 K/s for ascent`);
    expect(closed.event === "close" && closed.closedAt).toBe(MS + 1100);
  });

  it("takes no baseline from inside grace", () => {
    // Ascent's ramp from ignition's nominal, ending as rate grace ends. Noise falls on the ramp's
    // last reading and rises on the first after grace: 17 %/s against max 15 %/s.
    const valve = sensors.sensorTypes.valve_position.phases;
    const ramp = sensors.phases.find((p) => p.name === "ascent")!.rampSeconds;
    const gap = valve.ignition.nominal - valve.ascent.nominal;
    const values = normal(valve.ascent, 10).map((v, i) => v + gap * Math.max(0, 1 - i / 10 / ramp));

    expect(runRule(rateOfChange, values, "engine-1.valve_position", "ascent", 0)).toEqual([]);
  });

  it("fires on a spike starting at the end of grace", () => {
    const grace = sensors.rules.rate_of_change.graceSeconds;
    const values = [...normal(ASCENT, grace), ...spikeOf(ASCENT), ...normal(ASCENT, 2)];

    const events = runRule(rateOfChange, values, undefined, undefined, 0);

    // The jump up is the first reading after grace, so only a baseline; the fall fires.
    const end = MS + (grace + 2) * 1000;
    expect(events.map((e) => [e.event, e.openedAt])).toEqual([
      ["open", end],
      ["close", end],
    ]);
  });

  it("keeps an Alert open into a new Phase through its grace", () => {
    const [first] = rateOfChange(sensors, {}, steady(0, 2800), ctxAt("ignition"));
    const [state, [opened]] = rateOfChange(sensors, first, steady(1, 3500), ctxAt("ignition"));

    // Above ascent's max 3600 K too, so the Alert stays open.
    const [, events] = rateOfChange(sensors, state, steady(2, 3700), ctxAt("ascent", 0, SECOND + 2));

    expect(opened.event).toBe("open");
    expect(events.map((e) => [e.event, e.peakValue])).toEqual([["peak", 3700]]);
  });

  it("does not move the peak on normal readings", () => {
    // 3150 K is inside ascent's limits but further from nominal 3300 K than the peak.
    const fall = Array.from({ length: 9 }, (_, i) => 3390 - 30 * i);
    const closed = runRule(rateOfChange, [...times(10, 3300), 3400, ...fall, ...times(10, 3150)]).at(-1)!;
    expect([closed.event, closed.peakValue]).toEqual(["close", 3400]);
  });

  it("ignores readings with the same ts", () => {
    const [, events] = rateOfChange(sensors, {}, [{ ts: MS, value: 3300 }, { ts: MS, value: 3500 }], CTX);
    expect(events).toEqual([]);
  });
});

const VIBRATION = sensors.sensorTypes.vibration.phases.ascent;
const FUEL_FLOW = sensors.sensorTypes.fuel_flow.phases.ascent;
const WINDOW = sensors.rules.drift.windowSeconds;

/**
 * The simulator's slow_drift Fault on normal readings: ramp up to 3 x driftTolerance over
 * windowSeconds, hold, and ramp back down before the Fault ends.
 */
const slowDrift = (lim: Limits, seconds: number) =>
  normal(lim, seconds).map((v, i) => v + (3 * lim.driftTolerance * Math.min(i / 10, seconds - i / 10, WINDOW)) / WINDOW);

/** Same Fault as scenarios/drift.yaml: vibration drifts for 30 s, 20 s into the series. */
const DRIFTING = [...normal(VIBRATION, 20), ...slowDrift(VIBRATION, 30), ...normal(VIBRATION, 20)];
/** Same Fault as scenarios/stuck.yaml: fuel_flow holds its nominal for 10 s. */
const STUCK = [...normal(FUEL_FLOW, 2), ...Array(100).fill(FUEL_FLOW.nominal), ...normal(FUEL_FLOW, 2)];

describe("drift", () => {
  it("opens at the start of the sustained run and closes", () => {
    const [opened, closed] = runRule(drift, DRIFTING, "engine-1.vibration", "ascent", 20);

    // The mean leaves tolerance 8 s into the Fault; the Alert opens sustainSeconds later.
    expect(opened.openedAt).toBe(MS + 28000);
    expect(opened.event === "open" && opened.detail).toBe(
      "vibration mean 4.44132 g over 10 s is 1.44132 g from nominal 3 g, above tolerance 0.6 g for ascent",
    );
    // The mean is back within tolerance 1.7 s after the Fault ends.
    expect(closed.event === "close" && closed.closedAt).toBe(MS + 51700);
    expect(closed.peakValue).toBe(Math.max(...DRIFTING));
    validateAlert(opened, closed);
  });

  // 331 readings end at MS + 33000, sustainSeconds after the run's first reading.
  it.each([
    [330, []],
    [331, [MS + 28000]],
  ])("must last sustainSeconds: %d readings", (count, openedAt) => {
    const events = runRule(drift, DRIFTING.slice(0, count), "engine-1.vibration", "ascent", 20);
    expect(events.map((e) => e.openedAt)).toEqual(openedAt);
  });

  it.each([
    ["grace", 0, false],
    ["no grace", sensors.rules.drift.graceSeconds, true],
  ])("does not fire on the ramp after a Phase change (%s)", (_, ascentStartsAt, opens) => {
    // Ignition, then ascent ramps from ignition's nominal over its rampSeconds while the window
    // still holds ignition readings.
    const ignition = sensors.sensorTypes.chamber_temp.phases.ignition;
    const ramp = sensors.phases.find((p) => p.name === "ascent")!.rampSeconds;
    const gap = ignition.nominal - ASCENT.nominal;
    const values = [
      ...normal(ignition, 20),
      ...normal(ASCENT, 30).map((v, i) => v + gap * Math.max(0, 1 - i / 10 / ramp)),
    ];
    const events = feed(
      drift,
      Array.from({ length: 50 }, (_, n): [Point[], Context] => {
        const [phase, into]: [PhaseName, number] = n < 20 ? ["ignition", 20 + n] : ["ascent", ascentStartsAt + n - 20];
        const readings = values.slice(n * 10, n * 10 + 10).map((value, j) => ({ ts: MS + n * 1000 + j * 100, value }));
        return [readings, ctxAt(phase, into, SECOND + n)];
      }),
    );
    expect(events.some((e) => e.event === "open")).toBe(opens);
  });

  // A spike is threshold's anomaly: its readings are outside [min, max].
  it.each([0, 2])("stays quiet on a spike after %d s of normal readings", (before) => {
    expect(runRule(drift, [...normal(ASCENT, before), ...spikeOf(ASCENT), ...normal(ASCENT, 20)])).toEqual([]);
  });

  it("sums its window like Python's sum(), not a plain running sum", () => {
    // From 7 seconds of this value on, a plain running sum puts the mean back within tolerance
    // (closing the Alert); Python's compensated sum keeps it 1 ulp outside. Expected from rules.py.
    const events = feed(
      drift,
      Array.from({ length: 20 }, (_, n): [Point[], Context] => [
        [{ ts: MS + n * 1000, value: 0.10000000000000002 }],
        ctxAt("pre_launch", 20 + n, SECOND + n, "engine-1.fuel_flow"),
      ]),
    );

    expect(summary(events)).toEqual([["open", MS, undefined]]);
  });

  it("opens a run starting within grace at the end of grace", () => {
    // The mean leaves tolerance 10 s into the Phase, inside drift's 15 s grace.
    const values = [...normal(VIBRATION, 2), ...slowDrift(VIBRATION, 30), ...normal(VIBRATION, 20)];
    const [opened] = runRule(drift, values, "engine-1.vibration", "ascent", 0);
    expect(opened.openedAt).toBe(MS + sensors.rules.drift.graceSeconds * 1000);
  });
});

describe("flatline", () => {
  it("opens at the first stuck reading and closes when it moves", () => {
    const [opened, closed] = runRule(flatline, STUCK, "engine-1.fuel_flow");

    expect(opened.openedAt).toBe(MS + 2000);
    expect(opened.event === "open" && opened.detail).toBe("fuel_flow unchanged at 250 kg/s over 5 s for ascent");
    expect(closed.event === "close" && closed.closedAt).toBe(MS + 12000);
    expect(closed.peakValue).toBe(FUEL_FLOW.nominal);
    validateAlert(opened, closed);
  });

  // 51 equal readings at 10 Hz span exactly unchangedSeconds.
  it.each([
    [70, []],
    [71, [MS + 2000]],
  ])("must last unchangedSeconds: %d readings", (count, openedAt) => {
    const events = runRule(flatline, STUCK.slice(0, count), "engine-1.fuel_flow");
    expect(events.map((e) => e.openedAt)).toEqual(openedAt);
  });
});

describe.each([
  ["drift", drift, "engine-1.vibration", DRIFTING],
  ["flatline", flatline, "engine-1.fuel_flow", STUCK],
] as const)("%s", (_, rule, sensorId, values) => {
  it("changes nothing on redelivered seconds", () => {
    const once = runRule(rule, values, sensorId, "ascent", 20);
    expect(once).not.toEqual([]);
    expect(runRule(rule, values, sensorId, "ascent", 20, 2)).toEqual(once);
  });
});

/**
 * One dropout call per [n, kind] for second SECOND + n: P = tank_pressure present, C = present with
 * corrupt readings only, - = missing. State goes through JSON.
 */
function runDropout(batches: [number, string][], config = sensors, secondsInPhase = 10): AlertEvent[] {
  const calls = batches.map(([n, kind]): [Point[], Context] => [
    kind === "P" ? [{ ts: MS + n * 1000, value: 340 }] : [],
    ctxAt("ascent", secondsInPhase + n, SECOND + n, "engine-1.tank_pressure", kind === "C" ? 3 : 0),
  ]);
  return feed(dropout, calls, config);
}
const inOrder = (kinds: string): [number, string][] => [...kinds].map((kind, n) => [n, kind]);

describe("dropout", () => {
  it("opens after missingSeconds and closes when present again", () => {
    // Same Fault as scenarios/dropout.yaml: tank_pressure missing for 5 s.
    const [opened, closed] = runDropout(inOrder("PP-----PP"));

    const key = {
      flightId: FLIGHT_ID,
      sensorId: "engine-1.tank_pressure",
      rule: "dropout",
      openedAt: MS + 2000, // the first missing second
    };
    expect(opened).toEqual({
      event: "open",
      ...key,
      severity: "critical",
      phase: "ascent",
      peakValue: null,
      detail: "tank_pressure missing for 3 s in ascent",
    });
    expect(closed).toEqual({ event: "close", ...key, closedAt: MS + 7000, peakValue: null });
    validateAlert(opened, closed);
  });

  it.each(["P--P--P", "--C--C--"])("needs missingSeconds in a row: %s", (kinds) => {
    expect(runDropout(inOrder(kinds))).toEqual([]);
  });

  it("never fires on a present but corrupt sensor", () => {
    for (const { durationSeconds } of scenarios.corrupt) {
      expect(durationSeconds).toBeGreaterThan(sensors.rules.dropout.missingSeconds);
      expect(runDropout(inOrder(`P${"C".repeat(durationSeconds)}P`))).toEqual([]);
    }
  });

  it.each([
    ["----P", []],
    ["--------", [MS + 5000]],
  ])("does not count missing seconds within grace: %s", (kinds, openedAt) => {
    const config = { ...sensors, rules: { ...sensors.rules, dropout: { graceSeconds: 5, missingSeconds: 3 } } };
    expect(runDropout(inOrder(kinds), config, 0).map((e) => e.openedAt)).toEqual(openedAt);
  });

  it.each([
    [
      "redelivered missing second",
      [[0, "-"], [1, "-"], [1, "-"]],
      [],
    ],
    [
      "late present second",
      [[0, "-"], [1, "-"], [2, "-"], [1, "P"], [3, "P"]],
      [["open", MS, undefined], ["close", MS, MS + 3000]],
    ],
    [
      "redelivered missing second after close",
      [[0, "-"], [1, "-"], [2, "-"], [3, "P"], [2, "-"], [4, "-"], [5, "-"]],
      [["open", MS, undefined], ["close", MS, MS + 3000]],
    ],
  ] as [string, [number, string][], unknown[]][])("skips seconds at or before the last Batch: %s", (_, batches, expected) => {
    expect(summary(runDropout(batches))).toEqual(expected);
  });
});

