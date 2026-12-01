// Port of simulator/src/simulator/flight.py: the Flight schedule and sensor curves. Pure and
// deterministic; time is always passed in.
import type { PhaseName, SensorsConfig } from "./config";
import { seededRandom } from "./random";

/** One sensor's value at one instant (contracts/http-batch.schema.json#/$defs/reading). */
export interface Reading {
  sensorId: string;
  /** Epoch milliseconds on the Vehicle clock. */
  ts: number;
  value: number;
  unit: string;
}

/** One engine's Readings for one second of a Flight (contracts/http-batch.schema.json). */
export interface Batch {
  schemaVersion: 1;
  flightId: string;
  phase: PhaseName;
  engineId: string;
  /** Epoch second this Batch covers. */
  second: number;
  readings: Reading[];
}

/** One simulated run of the Vehicle; its id keys every Batch and Rule state. */
export interface Flight {
  flightId: string;
  /** Epoch second of the first pre_launch second. */
  start: number;
}

/** Seconds from a Flight's start to the start of Phase `name`. */
export function phaseStart(cfg: SensorsConfig, name: PhaseName): number {
  return cfg.phases
    .slice(0, cfg.phases.findIndex((p) => p.name === name))
    .reduce((sum, p) => sum + p.durationSeconds, 0);
}

/** A Flight's length in seconds: all its Phases. */
export function flightSeconds(cfg: SensorsConfig): number {
  return cfg.phases.reduce((sum, p) => sum + p.durationSeconds, 0);
}

/** A Flight starting at epoch second `start`; its id is the UTC start time plus a suffix drawn from `seed`. */
export function startFlight(start: number, seed: string): Flight {
  const stamp = new Date(start * 1000).toISOString().slice(0, 19).replace(/[-:]/g, "");
  const suffix = Math.floor(seededRandom(seed)() * 0x10000).toString(16).padStart(4, "0");
  return { flightId: `${stamp}Z-${suffix}`, start };
}

/** [Phase index, seconds into that Phase] for an offset from the Flight's start; null outside the Flight. */
export function phaseAt(cfg: SensorsConfig, offset: number): [number, number] | null {
  // flight.py has no lower bound and raises (ZeroDivisionError) before the start; the Demo gets null.
  if (offset < 0) return null;
  for (const [i, p] of cfg.phases.entries()) {
    if (offset < p.durationSeconds) return [i, offset];
    offset -= p.durationSeconds;
  }
  return null;
}

/** One engine's Batch for an epoch second; null outside the Flight. */
export function makeBatch(cfg: SensorsConfig, flight: Flight, engine: number, second: number): Batch | null {
  const at = phaseAt(cfg, second - flight.start);
  if (!at) return null;
  const [i, into] = at;
  // Per-Batch random source: the output depends only on (Flight, engine, second), not on call order.
  const random = seededRandom(`${flight.flightId}:${engine}:${second}`);
  const hz = cfg.rateHz;
  const engineId = `engine-${engine}`;
  const readings: Reading[] = [];
  for (const [sensor, type] of Object.entries(cfg.sensorTypes)) {
    for (let k = 0; k < hz; k++) {
      readings.push({
        sensorId: `${engineId}.${sensor}`,
        ts: second * 1000 + Math.floor((k * 1000) / hz),
        value: value(cfg, sensor, i, into + k / hz, random),
        unit: type.unit,
      });
    }
  }
  return { schemaVersion: 1, flightId: flight.flightId, phase: cfg.phases[i].name, engineId, second, readings };
}

/** Ramp from the previous Phase's nominal over rampSeconds, then hold nominal; plus uniform noise. Never rounded. */
function value(cfg: SensorsConfig, sensor: string, i: number, t: number, random: () => number): number {
  const phase = cfg.phases[i];
  const limits = cfg.sensorTypes[sensor].phases;
  const { nominal, noise } = limits[phase.name];
  let v = nominal;
  if (t < phase.rampSeconds) {
    const prev = limits[cfg.phases[i - 1].name].nominal;
    v = prev + ((nominal - prev) * t) / phase.rampSeconds;
  }
  return v + noise * (2 * random() - 1);
}
