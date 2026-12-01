// Port of the detect tests in processor/tests/test_alerts.py: the per-Batch evaluation, without Valkey.
import { describe, expect, it } from "vitest";
import { sensors } from "../src/config";
import { detect, newRuleStore, type RuleStore } from "../src/detect";
import type { Batch } from "../src/flight";
import type { AlertEvent } from "../src/rules";
import { expectValid } from "./contracts";

/** First second of a test Flight, in ascent. */
const SECOND = 1794233041;
/** Starts at SECOND. */
const FLIGHT_ID = "20261109T140401Z-7f3a";
const MS = SECOND * 1000;
const CHAMBER = sensors.sensorTypes.chamber_temp.phases.ascent;
/** Same shape as the simulator's spike Fault. */
const SPIKE = CHAMBER.nominal + CHAMBER.max - CHAMBER.min + CHAMBER.maxRatePerSec;

/**
 * The Batch for second n of a Flight's ascent: every sensor normal, alternating at the edge of
 * noise, except chamber_temp at SPIKE in `spike` seconds and the sensor types in `missing`.
 */
function batch(n: number, { spike = [] as number[], missing = [] as string[] } = {}): Batch {
  const second = SECOND + n;
  const readings = Object.entries(sensors.sensorTypes)
    .filter(([type]) => !missing.includes(type))
    .flatMap(([type, spec]) => {
      const lim = spec.phases.ascent;
      return Array.from({ length: 10 }, (_, j) => ({
        sensorId: `engine-1.${type}`,
        ts: second * 1000 + j * 100,
        value: type === "chamber_temp" && spike.includes(n) ? SPIKE : lim.nominal + lim.noise * (-1) ** j,
        unit: spec.unit,
      }));
    });
  const made: Batch = { schemaVersion: 1, flightId: FLIGHT_ID, phase: "ascent", engineId: "engine-1", second, readings };
  expectValid("http-batch.schema.json", made);
  return made;
}

function record(store: RuleStore, batches: Batch[]): AlertEvent[] {
  return batches.flatMap((b) => detect(sensors, store, b));
}

describe("detect", () => {
  it("runs the value Rules on present sensors and dropout on every expected one", () => {
    const store = newRuleStore();
    detect(sensors, store, batch(0, { missing: ["fuel_flow", "vibration"] }), { "engine-1.vibration": 10 });

    const present = ["chamber_temp", "tank_pressure", "valve_position"];
    const expected = Object.keys(sensors.sensorTypes).flatMap((t) =>
      ["dropout", ...(present.includes(t) ? ["threshold", "rate_of_change", "drift", "flatline"] : [])].map(
        (rule) => `${FLIGHT_ID}:engine-1.${t}:${rule}`,
      ),
    );
    expect([...store.rules.keys()].sort()).toEqual(expected.sort());
  });

  it("takes the earliest second seen in a Phase as its start", () => {
    const store = newRuleStore();
    record(store, [batch(3), batch(0), batch(5)]);
    expect([...store.phaseStarts]).toEqual([[`${FLIGHT_ID}:ascent`, SECOND]]);
  });

  it("opens no Alert within grace of the Phase start", () => {
    const store = newRuleStore();
    // threshold grace is 5 s from the first second seen in ascent
    expect(record(store, [4, 5, 6, 7, 8].map((n) => batch(n, { spike: [8] })))).toEqual([]);

    const events = record(store, [batch(9, { spike: [9] })]);

    expect(events.map((e) => [e.event, e.rule, e.openedAt])).toEqual([["open", "threshold", MS + 9000]]);
  });

  it("returns events sensor by sensor, in the processor's Rule order", () => {
    const store = newRuleStore();
    const events = record(store, [
      ...[0, 1, 2, 3, 4, 5].map((n) => batch(n)),
      ...[6, 7, 8].map((n) => batch(n, { missing: ["tank_pressure"] })),
      batch(9, { spike: [9] }),
    ]);

    expect(events.map((e) => [e.event, e.sensorId, e.rule])).toEqual([
      ["open", "engine-1.tank_pressure", "dropout"],
      ["open", "engine-1.chamber_temp", "threshold"],
      ["open", "engine-1.chamber_temp", "rate_of_change"],
      ["close", "engine-1.tank_pressure", "dropout"],
    ]);
  });

  it("keeps each Flight's state apart", () => {
    const store = newRuleStore();
    record(store, [batch(0), batch(5)]);
    const other = { ...batch(5, { spike: [5] }), flightId: "20261109T140406Z-0001" };

    // The other Flight's ascent starts at its own first second, so the spike is within grace.
    expect(detect(sensors, store, other)).toEqual([]);
  });
});
