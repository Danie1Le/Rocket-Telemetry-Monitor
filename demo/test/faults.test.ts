import { describe, expect, it } from "vitest";
import { scenarios, sensors, type Fault } from "../src/config";
import { applyFaults } from "../src/faults";
import { flightSeconds, phaseAt, type Batch } from "../src/flight";
import { batchAt as clean, flight, fly, series, valuesOf } from "./flights";

const faulted = (offset: number, ...faults: Fault[]) => applyFaults(sensors, faults, flight, clean(offset));
const AT = 60;
const FOR = 10;
const fault = (kind: Fault["kind"], sensor = "chamber_temp", startSecond = AT, durationSeconds = FOR): Fault => ({
  kind,
  engine: 1,
  sensor,
  startSecond,
  durationSeconds,
});
const ascent = (sensor: string) => sensors.sensorTypes[sensor].phases.ascent;
const hz = sensors.rateHz;

describe("applyFaults", () => {
  it.each(["spike", "dropout", "stuck_value", "slow_drift"] as const)(
    "%s changes only its sensor, for exactly its duration, on its own engine",
    (kind) => {
      const { clean: before, faulted: after } = fly([fault(kind)]);
      const changed = before.flatMap((c, i) =>
        JSON.stringify(c) === JSON.stringify(after[i]) ? [] : [[c.second - flight.start, c.engineId]],
      );
      expect(changed).toEqual(Array.from({ length: FOR }, (_, k) => [AT + k, "engine-1"]));
      const rest = (b: Batch) => b.readings.filter((r) => r.sensorId !== "engine-1.chamber_temp");
      before.forEach((c, i) => expect(rest(after[i])).toEqual(rest(c)));
    },
  );

  it("spike breaks max and the rate limit on the way in and out", () => {
    const lim = ascent("chamber_temp");
    const { faulted: after } = fly([fault("spike", "chamber_temp", AT, 2)]);
    const values = series(after, "engine-1.chamber_temp").map(([, v]) => v);
    const prev = values[AT * hz - 1];
    const next = values[(AT + 2) * hz];
    const during = values.slice(AT * hz, (AT + 2) * hz);
    expect(during).toHaveLength(2 * hz);
    expect(Math.min(...during)).toBeGreaterThan(lim.max);
    expect((during[0] - prev) * hz).toBeGreaterThan(lim.maxRatePerSec);
    expect((during[during.length - 1] - next) * hz).toBeGreaterThan(lim.maxRatePerSec);
    expect(next).toBeLessThanOrEqual(lim.max);
  });

  it("spike lifts every reading by its Batch's phase's max - min + maxRatePerSec, across a Phase change", () => {
    // Ascent ends at 160: 155-159 use ascent limits, 160-164 engine_cutoff's.
    const { clean: before, faulted: after } = fly([fault("spike", "chamber_temp", 155, 10)]);
    const lift = (name: "ascent" | "engine_cutoff") => {
      const l = sensors.sensorTypes.chamber_temp.phases[name];
      return l.max - l.min + l.maxRatePerSec;
    };
    expect(lift("ascent")).not.toBe(lift("engine_cutoff"));
    for (let offset = 155; offset < 165; offset++) {
      const [phase] = phaseAt(sensors, offset)!;
      expect(sensors.phases[phase].name).toBe(offset < 160 ? "ascent" : "engine_cutoff");
      const i = offset * 2; // engine 1
      const was = valuesOf(before[i], "chamber_temp");
      valuesOf(after[i], "chamber_temp").forEach((v, k) =>
        expect(v - was[k]).toBeCloseTo(lift(offset < 160 ? "ascent" : "engine_cutoff"), 9),
      );
    }
  });

  it("dropout removes the sensor's readings for exactly its duration and keeps every other sensor's", () => {
    const { clean: before, faulted: after } = fly([fault("dropout", "tank_pressure", AT, 5)]);
    const missing = after.flatMap((b) =>
      b.engineId === "engine-1" && valuesOf(b, "tank_pressure").length === 0 ? [b.second - flight.start] : [],
    );
    expect(missing).toEqual([60, 61, 62, 63, 64]);
    const rest = (b: Batch) => b.readings.filter((r) => r.sensorId !== "engine-1.tank_pressure");
    after.forEach((b, i) => expect(rest(b)).toEqual(rest(before[i])));
  });

  it("stuck_value holds the sensor exactly at its phase's nominal, then moves again", () => {
    const { faulted: after } = fly([fault("stuck_value", "fuel_flow")]);
    const s = series(after, "engine-1.fuel_flow");
    const during = new Set(s.filter(([t]) => t >= AT && t < AT + FOR).map(([, v]) => v));
    expect(during).toEqual(new Set([ascent("fuel_flow").nominal]));
    expect(new Set(s.filter(([t]) => t === AT + FOR).map(([, v]) => v)).size).toBe(hz);
  });

  it.each(Object.keys(sensors.sensorTypes))(
    "slow_drift on %s fires only drift: under max, no step over maxRatePerSec, mean out of tolerance past sustainSeconds",
    (sensor) => {
      const lim = ascent(sensor);
      const { windowSeconds, sustainSeconds } = sensors.rules.drift;
      const [f] = scenarios.drift;
      const end = f.startSecond + f.durationSeconds;
      const { faulted: after } = fly([{ ...f, sensor }]);
      const values = series(after, `engine-1.${sensor}`)
        .filter(([t]) => t < end + windowSeconds)
        .map(([, v]) => v);
      expect(Math.max(...values)).toBeLessThan(lim.max);
      const steps = values.slice(f.startSecond * hz - 1).flatMap((v, i, a) => (i ? [Math.abs(v - a[i - 1]) * hz] : []));
      expect(Math.max(...steps)).toBeLessThan(lim.maxRatePerSec);
      // Rolling mean at the end of each second of the Fault.
      const window = windowSeconds * hz;
      const out: boolean[] = [];
      for (let e = (f.startSecond + 1) * hz; e <= end * hz; e += hz) {
        const mean = values.slice(e - window, e).reduce((a, b) => a + b, 0) / window;
        out.push(Math.abs(mean - lim.nominal) > lim.driftTolerance);
      }
      const firstOut = out.indexOf(true);
      expect(firstOut).toBeGreaterThanOrEqual(0);
      expect(out.slice(firstOut).every(Boolean)).toBe(true);
      expect(out.length - 1 - firstOut).toBeGreaterThan(sustainSeconds);
    },
  );

  it("slow_drift ramps up over the drift window, holds 3x driftTolerance, then ramps back down", () => {
    // vibration in ascent: driftTolerance 0.6, so the cap is 1.8; windowSeconds 10; Fault at 60-89.
    const { clean: before, faulted: after } = fly([fault("slow_drift", "vibration", AT, 30)]);
    const was = series(before, "engine-1.vibration");
    const now = series(after, "engine-1.vibration");
    const shift = (i: number) => now[i][1] - was[i][1];
    for (let i = AT * hz; i < (AT + 30) * hz; i++) {
      expect(shift(i)).toBeCloseTo((1.8 * Math.min(i / hz - AT, 30 - (i / hz - AT), 10)) / 10, 9);
    }
    expect(shift(AT * hz)).toBe(0);
    expect(shift(75 * hz)).toBeCloseTo(1.8, 9);
    expect(shift(90 * hz - 1)).toBeCloseTo(0.018, 9);
  });

  it("applies every active Fault, and nothing when there are none", () => {
    const batch = faulted(70, fault("dropout", "tank_pressure", AT, 30), fault("stuck_value", "fuel_flow", AT, 30));
    expect(valuesOf(batch, "tank_pressure")).toEqual([]);
    expect(valuesOf(batch, "fuel_flow")).toEqual(Array(10).fill(250));
    expect(faulted(70)).toEqual(clean(70));
  });

  it("leaves corrupt readings to ingest: a corrupt_* kind changes nothing the Rules see, over a whole Flight", () => {
    expect(scenarios.corrupt.length).toBeGreaterThan(0);
    for (const f of scenarios.corrupt) {
      const { clean: before, faulted: after } = fly([f]);
      expect(after).toEqual(before);
    }
  });

  it("ignores a Fault on another engine or starting at the Flight's end", () => {
    const { clean: before, faulted: after } = fly([
      { ...fault("spike"), engine: 3 },
      fault("spike", "chamber_temp", flightSeconds(sensors)),
    ]);
    expect(after).toEqual(before);
  });
});
