// Port of simulator/src/simulator/faults.py: Faults post-process a Batch from makeBatch.
import type { Fault, Limits, SensorsConfig } from "./config";
import type { Batch, Flight } from "./flight";

/** slow_drift's peak offset, in driftTolerance units. */
const DRIFT_CAP = 3;

/**
 * Applies every Fault active in the Batch's second, in place, and returns the Batch.
 * A Fault's startSecond counts from its Flight's start.
 *
 * corrupt_* kinds change nothing: in the system, ingest drops corrupt readings and the processor
 * counts the sensor as present, so the Rules see a healthy sensor. The Demo has no ingest (ADR 0002),
 * and leaving the readings as they are gives the Rules that same view.
 */
export function applyFaults(cfg: SensorsConfig, faults: Fault[], flight: Flight, batch: Batch): Batch {
  const offset = batch.second - flight.start;
  for (const fault of faults) {
    const start = fault.startSecond;
    if (
      batch.engineId !== `engine-${fault.engine}` ||
      offset < start ||
      offset >= start + fault.durationSeconds ||
      fault.kind.startsWith("corrupt_")
    ) {
      continue;
    }
    const sensorId = `${batch.engineId}.${fault.sensor}`;
    if (fault.kind === "dropout") {
      batch.readings = batch.readings.filter((r) => r.sensorId !== sensorId);
      continue;
    }
    const limits = cfg.sensorTypes[fault.sensor].phases[batch.phase];
    const startMs = (flight.start + start) * 1000;
    for (const r of batch.readings) {
      if (r.sensorId === sensorId) r.value = faulted(cfg, fault, r.value, (r.ts - startMs) / 1000, limits);
    }
  }
  return batch;
}

/** A reading's value `t` seconds into a spike, stuck_value or slow_drift Fault. */
function faulted(cfg: SensorsConfig, fault: Fault, value: number, t: number, limits: Limits): number {
  if (fault.kind === "spike") {
    // From any in-limit value this lands above max, and the jump (>= maxRatePerSec, as noise
    // <= (max - min) / 2) happens within one reading, so the rate exceeds maxRatePerSec too.
    return value + limits.max - limits.min + limits.maxRatePerSec;
  }
  if (fault.kind === "stuck_value") return limits.nominal;
  // slow_drift: ramp up over the drift window, hold the cap, and ramp back down before the Fault
  // ends, since even a cap of driftTolerance dropped in one reading breaks maxRatePerSec.
  const window = cfg.rules.drift.windowSeconds;
  const ramp = Math.min(t, fault.durationSeconds - t, window) / window;
  return value + DRIFT_CAP * limits.driftTolerance * ramp;
}
