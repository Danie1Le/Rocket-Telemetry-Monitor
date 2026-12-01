import { sensors } from "../src/config";
import { makeBatch, startFlight, type Batch } from "../src/flight";

/** 2026-11-30T07:55:04Z. Phases from it: pre_launch 0-29, ignition 30-39, ascent 40-159 (ramp over by 45), engine_cutoff 160-179. */
export const START = 1_796_025_304;
export const flight = startFlight(START, "seed-1");

/** The clean Batch `offset` seconds into `flight`. */
export function batchAt(offset: number, engine = 1): Batch {
  const batch = makeBatch(sensors, flight, engine, START + offset);
  if (!batch) throw new Error(`no batch at +${offset}`);
  return batch;
}

/** One sensor's values in a Batch, in reading order. */
export function valuesOf(batch: Batch, sensor: string): number[] {
  return batch.readings.filter((r) => r.sensorId === `${batch.engineId}.${sensor}`).map((r) => r.value);
}
