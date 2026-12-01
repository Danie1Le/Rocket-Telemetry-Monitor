import { describe, expect, it } from "vitest";
import { sensors } from "../src/config";
import { flightSeconds, makeBatch, phaseAt, phaseStart, startFlight } from "../src/flight";
import { expectValid } from "./contracts";
import { START, batchAt, flight, valuesOf } from "./flights";

describe("Flight schedule", () => {
  it("lasts the sum of its phases", () => {
    expect(flightSeconds(sensors)).toBe(180);
  });

  it.each([
    [0, [0, 0]],
    [29, [0, 29]],
    [30, [1, 0]],
    [40, [2, 0]],
    [159, [2, 119]],
    [179, [3, 19]],
  ])("puts offset %i in phase and second %j", (offset, expected) => {
    expect(phaseAt(sensors, offset)).toEqual(expected);
  });

  it.each([-1, 180, 1000])("has no phase at offset %i, outside the Flight", (offset) => {
    expect(phaseAt(sensors, offset)).toBeNull();
  });
});

describe("phaseStart", () => {
  it.each([
    ["pre_launch", 0],
    ["ignition", 30],
    ["ascent", 40],
    ["engine_cutoff", 160],
  ] as const)("starts %s at %i s", (name, seconds) => {
    expect(phaseStart(sensors, name)).toBe(seconds);
  });
});

describe("startFlight", () => {
  it("names the Flight after its UTC start time and a seeded suffix", () => {
    expect(flight.flightId).toMatch(/^20261130T075504Z-[0-9a-f]{4}$/);
    expect(flight.start).toBe(START);
  });

  it("is deterministic per seed", () => {
    expect(startFlight(START, "seed-1")).toEqual(flight);
    const ids = new Set(["a", "b", "c", "d"].map((seed) => startFlight(START, seed).flightId));
    expect(ids.size).toBe(4);
  });
});

describe("makeBatch", () => {
  it("holds rateHz readings per sensor, in the Batch's second, shaped like the HTTP batch contract", () => {
    const batch = batchAt(45);
    expectValid("http-batch.schema.json", batch);
    for (const reading of batch.readings) expectValid("http-batch.schema.json#/$defs/reading", reading);
    expect(batch).toMatchObject({
      schemaVersion: 1,
      flightId: flight.flightId,
      phase: "ascent",
      engineId: "engine-1",
      second: START + 45,
    });
    expect(batch.readings).toHaveLength(5 * 10);
    const chamber = batch.readings.filter((r) => r.sensorId === "engine-1.chamber_temp");
    expect(chamber.map((r) => r.ts - (START + 45) * 1000)).toEqual([0, 100, 200, 300, 400, 500, 600, 700, 800, 900]);
    expect(chamber.every((r) => r.unit === "K")).toBe(true);
  });

  it("names the engine it is for", () => {
    const batch = batchAt(45, 2);
    expect(batch.engineId).toBe("engine-2");
    expect(batch.readings[0]?.sensorId).toBe("engine-2.chamber_temp");
  });

  it("is null outside the Flight", () => {
    expect(makeBatch(sensors, flight, 1, START - 1)).toBeNull();
    expect(makeBatch(sensors, flight, 1, START + 180)).toBeNull();
  });

  it("keeps every reading within noise of nominal once a phase's ramp is over", () => {
    for (const [offset, phase] of [
      [0, "pre_launch"],
      [35, "ignition"],
      [100, "ascent"],
      [175, "engine_cutoff"],
    ] as const) {
      const batch = batchAt(offset);
      for (const [sensor, type] of Object.entries(sensors.sensorTypes)) {
        const { nominal, noise } = type.phases[phase];
        for (const value of valuesOf(batch, sensor)) {
          expect(Math.abs(value - nominal)).toBeLessThanOrEqual(noise);
        }
      }
    }
  });

  it("is noisy, not constant, so flatline cannot fire on a healthy sensor", () => {
    expect(new Set(valuesOf(batchAt(100), "fuel_flow")).size).toBe(10);
  });

  it("ramps linearly from the previous phase's nominal over rampSeconds", () => {
    // ascent ramps chamber_temp from 2800 (ignition) to 3300 over 5 s: 100 K a second; noise is 30.
    const at = (offset: number) => valuesOf(batchAt(offset), "chamber_temp");
    for (const [offset, start] of [
      [40, 2800],
      [42, 3000],
      [44, 3200],
    ] as const) {
      at(offset).forEach((value, k) => expect(Math.abs(value - (start + 10 * k))).toBeLessThanOrEqual(30));
    }
    at(45).forEach((value) => expect(Math.abs(value - 3300)).toBeLessThanOrEqual(30));
  });

  it("ramps through ignition and into engine_cutoff", () => {
    // ignition ramps chamber_temp 290 -> 2800 over 2 s: offset 31 is halfway (1545), 32 is nominal.
    expect(Math.abs(valuesOf(batchAt(31), "chamber_temp")[0] - 1545)).toBeLessThanOrEqual(30);
    expect(Math.abs(valuesOf(batchAt(32), "chamber_temp")[0] - 2800)).toBeLessThanOrEqual(30);
    // engine_cutoff (offset 160) starts from ascent's nominal.
    const { nominal } = sensors.sensorTypes.chamber_temp.phases.ascent;
    expect(Math.abs(valuesOf(batchAt(160), "chamber_temp")[0] - nominal)).toBeLessThanOrEqual(30);
  });

  it("depends only on the Flight, engine and second, not on call order", () => {
    const later = batchAt(101);
    const first = batchAt(100);
    expect(batchAt(101)).toEqual(later);
    expect(batchAt(100)).toEqual(first);
    expect(valuesOf(first, "chamber_temp")).not.toEqual(valuesOf(later, "chamber_temp"));
    expect(valuesOf(batchAt(100, 2), "chamber_temp")).not.toEqual(valuesOf(first, "chamber_temp"));
  });

  it("differs between seeds", () => {
    const other = makeBatch(sensors, startFlight(START, "seed-2"), 1, START + 100);
    expect(other?.readings.map((r) => r.value)).not.toEqual(batchAt(100).readings.map((r) => r.value));
  });
});

describe("a whole Flight", () => {
  const batches = Array.from({ length: flightSeconds(sensors) }, (_, offset) => batchAt(offset));

  it("is one contract-valid Batch per second, with evenly spaced readings", () => {
    const step = 1000 / sensors.rateHz;
    batches.forEach((batch, offset) => {
      expectValid("http-batch.schema.json", batch);
      expect(batch.second).toBe(START + offset);
      expect(batch.readings).toHaveLength(Object.keys(sensors.sensorTypes).length * sensors.rateHz);
      for (const sensor of Object.keys(sensors.sensorTypes)) {
        const ts = batch.readings.filter((r) => r.sensorId === `engine-1.${sensor}`).map((r) => r.ts);
        expect(ts).toEqual(Array.from({ length: sensors.rateHz }, (_, k) => batch.second * 1000 + step * k));
      }
    });
  });

  it("runs the Phases in order, each for its duration", () => {
    const seen = batches.map((b) => b.phase);
    for (const p of sensors.phases) expect(seen.filter((name) => name === p.name)).toHaveLength(p.durationSeconds);
    expect([...new Set(seen)]).toEqual(sensors.phases.map((p) => p.name));
  });

  it("stays within [min, max] once graceSeconds into a Phase, and never repeats a value", () => {
    const grace = sensors.rules.threshold.graceSeconds;
    const phaseStart = new Map<string, number>();
    const last = new Map<string, number>();
    for (const [offset, batch] of batches.entries()) {
      if (!phaseStart.has(batch.phase)) phaseStart.set(batch.phase, offset);
      for (const r of batch.readings) {
        expect(r.value).not.toBe(last.get(r.sensorId));
        last.set(r.sensorId, r.value);
        if (offset - (phaseStart.get(batch.phase) ?? 0) >= grace) {
          const { min, max } = sensors.sensorTypes[r.sensorId.split(".")[1]].phases[batch.phase];
          expect(r.value).toBeGreaterThanOrEqual(min);
          expect(r.value).toBeLessThanOrEqual(max);
        }
      }
    }
  });
});
