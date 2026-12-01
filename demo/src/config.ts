// The repo's own sensors.yaml and scenarios/, bundled at build time by the yaml plugin in
// vite.config.ts: the Demo reads the same config as the services and fetches nothing (ADR 0002).
import sensorsYaml from "../../sensors.yaml";

/** The Phases of a Flight, in flight order. */
export type Severity = "warning" | "critical";
export type PhaseName = "pre_launch" | "ignition" | "ascent" | "engine_cutoff";

/** One sensor's normal behaviour and limits in one Phase. */
export interface Limits {
  nominal: number;
  noise: number;
  min: number;
  max: number;
  maxRatePerSec: number;
  driftTolerance: number;
}

/**
 * The fields of sensors.yaml the Demo reads. The whole shape is contracts/sensors.schema.json,
 * which test/config.test.ts checks the bundled file against.
 */
export interface SensorsConfig {
  rateHz: number;
  phases: { name: PhaseName; durationSeconds: number; rampSeconds: number }[];
  rules: {
    threshold: { graceSeconds: number };
    rate_of_change: { graceSeconds: number };
    drift: { graceSeconds: number; windowSeconds: number; sustainSeconds: number };
    dropout: { graceSeconds: number; missingSeconds: number };
    flatline: { graceSeconds: number; unchangedSeconds: number };
  };
  sensorTypes: Record<string, { unit: string; severity: Severity; phases: Record<PhaseName, Limits> }>;
}

/** One Fault of a Scenario (contracts/scenario.schema.json). corrupt_* kinds are corrupt readings, not Faults. */
export interface Fault {
  kind:
    | "spike"
    | "dropout"
    | "stuck_value"
    | "slow_drift"
    | "corrupt_unit"
    | "corrupt_missing"
    | "corrupt_stale"
    | "corrupt_future";
  engine: number;
  sensor: string;
  /** Seconds from the Flight's start. */
  startSecond: number;
  durationSeconds: number;
}

export const sensors = sensorsYaml as SensorsConfig;

/** Each scenarios/<name>.yaml's Faults, keyed by <name>. */
export const scenarios: Record<string, Fault[]> = Object.fromEntries(
  Object.entries(
    import.meta.glob<{ faults: Fault[] }>("../../scenarios/*.yaml", {
      eager: true,
      import: "default",
    }),
  ).map(([path, scenario]) => [path.slice(path.lastIndexOf("/") + 1, -".yaml".length), scenario.faults]),
);
