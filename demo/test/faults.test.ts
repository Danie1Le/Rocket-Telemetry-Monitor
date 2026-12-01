import { describe, expect, it } from "vitest";
import { scenarios, sensors, type Fault } from "../src/config";
import { applyFaults } from "../src/faults";
import { batchAt as clean, flight, valuesOf } from "./flights";

const faulted = (offset: number, ...faults: Fault[]) => applyFaults(sensors, faults, flight, clean(offset));
const fault = (kind: Fault["kind"], sensor: string, startSecond = 60, durationSeconds = 30): Fault => ({
  kind,
  engine: 1,
  sensor,
  startSecond,
  durationSeconds,
});
/** Each faulted reading's value minus its clean value, for one sensor. */
const shift = (offset: number, f: Fault) => {
  const before = valuesOf(clean(offset), f.sensor);
  return valuesOf(faulted(offset, f), f.sensor).map((v, k) => v - before[k]);
};

describe("applyFaults", () => {
  it("spike lifts every reading by max - min + maxRatePerSec, above max", () => {
    // chamber_temp in ascent: max 3600, min 3100, maxRatePerSec 900, so +1400 lands near 4700.
    const spike = fault("spike", "chamber_temp");
    for (const d of shift(70, spike)) expect(d).toBeCloseTo(1400, 9);
    for (const v of valuesOf(faulted(70, spike), "chamber_temp")) expect(v).toBeGreaterThan(3600);
  });

  it("spike uses the limits of the Batch's phase", () => {
    // engine_cutoff: max 900, min 400, maxRatePerSec 300.
    for (const d of shift(170, fault("spike", "chamber_temp", 165, 10))) expect(d).toBeCloseTo(800, 9);
  });

  it("dropout removes the sensor's readings and keeps every other sensor's", () => {
    const batch = faulted(70, fault("dropout", "tank_pressure"));
    expect(valuesOf(batch, "tank_pressure")).toEqual([]);
    expect(batch.readings).toEqual(clean(70).readings.filter((r) => r.sensorId !== "engine-1.tank_pressure"));
  });

  it("stuck_value holds the sensor exactly at its phase's nominal", () => {
    expect(valuesOf(faulted(70, fault("stuck_value", "fuel_flow")), "fuel_flow")).toEqual(Array(10).fill(250));
  });

  it("slow_drift ramps up over the drift window, holds 3x driftTolerance, then ramps back down", () => {
    // vibration in ascent: driftTolerance 0.6, so the cap is 1.8; windowSeconds 10; fault at 60-89.
    const drift = fault("slow_drift", "vibration");
    const expected = (t: number) => (1.8 * Math.min(t, 30 - t, 10)) / 10;
    for (const offset of [60, 65, 69, 70, 75, 80, 85, 89]) {
      shift(offset, drift).forEach((d, k) => expect(d).toBeCloseTo(expected(offset - 60 + k / 10), 9));
    }
    expect(shift(60, drift)[0]).toBe(0);
    expect(shift(75, drift)[0]).toBeCloseTo(1.8, 9);
    expect(shift(89, drift)[9]).toBeCloseTo(0.018, 9);
  });

  it("leaves every other sensor alone", () => {
    const batch = faulted(70, fault("spike", "chamber_temp"));
    expect(batch.readings.filter((r) => r.sensorId !== "engine-1.chamber_temp")).toEqual(
      clean(70).readings.filter((r) => r.sensorId !== "engine-1.chamber_temp"),
    );
  });

  it("is active from startSecond up to, not including, startSecond + durationSeconds", () => {
    const spike = fault("spike", "chamber_temp", 60, 2);
    expect(faulted(59, spike)).toEqual(clean(59));
    expect(shift(60, spike)[0]).toBeCloseTo(1400, 9);
    expect(shift(61, spike)[9]).toBeCloseTo(1400, 9);
    expect(faulted(62, spike)).toEqual(clean(62));
  });

  it("applies only to its own engine", () => {
    const batch = clean(70, 2);
    expect(applyFaults(sensors, [fault("dropout", "tank_pressure")], flight, structuredClone(batch))).toEqual(batch);
  });

  it("applies every active Fault, and nothing when there are none", () => {
    const batch = faulted(70, fault("dropout", "tank_pressure"), fault("stuck_value", "fuel_flow"));
    expect(valuesOf(batch, "tank_pressure")).toEqual([]);
    expect(valuesOf(batch, "fuel_flow")).toEqual(Array(10).fill(250));
    expect(faulted(70)).toEqual(clean(70));
  });

  it("leaves corrupt readings to ingest: a corrupt_* kind changes nothing the Rules see", () => {
    for (const f of scenarios.corrupt) {
      const offset = f.startSecond + 1;
      expect(faulted(offset, f)).toEqual(clean(offset));
    }
  });
});
