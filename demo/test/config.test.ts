import { describe, expect, it } from "vitest";
import { byFileName, scenarios, sensors } from "../src/config";
import { expectValid } from "./contracts";

describe("byFileName", () => {
  it("keys by file name without the directory and the extension, which may be empty", () => {
    const glob = { "../../a/b.schema.json": 1, "./c.schema.json": 2 };
    expect(byFileName(glob, ".json")).toEqual({ "b.schema": 1, "c.schema": 2 });
    expect(byFileName(glob, "")).toEqual({ "b.schema.json": 1, "c.schema.json": 2 });
  });
});

describe("bundled config", () => {
  it("is the repo's sensors.yaml and satisfies its contract", () => {
    expectValid("sensors.schema.json", sensors);
    expect(sensors.rateHz).toBe(10);
    expect(Object.keys(sensors.sensorTypes)).toEqual([
      "chamber_temp",
      "tank_pressure",
      "fuel_flow",
      "valve_position",
      "vibration",
    ]);
  });

  it("has every scenario by file name, each satisfying its contract", () => {
    expect(Object.keys(scenarios).sort()).toEqual([
      "corrupt",
      "drift",
      "dropout",
      "none",
      "spike",
      "stuck",
    ]);
    for (const faults of Object.values(scenarios)) {
      expectValid("scenario.schema.json", { faults });
    }
    expect(scenarios.spike).toEqual([
      { kind: "spike", engine: 1, sensor: "chamber_temp", startSecond: 60, durationSeconds: 2 },
    ]);
    expect(scenarios.none).toEqual([]);
  });
});
