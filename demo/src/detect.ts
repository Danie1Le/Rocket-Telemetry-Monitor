// Port of the per-Batch evaluation in processor/src/processor/alerts.py (`detect` and `_step`),
// minus Valkey, DynamoDB and SNS: rule state lives in memory, and events are returned, not written.
import type { SensorsConfig } from "./config";
import type { Batch } from "./flight";
import { drift, dropout, flatline, rateOfChange, threshold, type AlertEvent, type RuleState } from "./rules";

/** The value Rules, in the processor's order (VALUE_RULES); dropout runs after them. */
const VALUE_RULES = { threshold, rate_of_change: rateOfChange, drift, flatline };

/** In-memory stand-in for the processor's Valkey keys, kept apart per Flight like theirs. */
export interface RuleStore {
  /** Earliest second seen in each Phase, keyed `<flightId>:<phase>`. */
  phaseStarts: Map<string, number>;
  /** Each Rule's state, keyed `<flightId>:<sensorId>:<rule>`. */
  rules: Map<string, RuleState>;
}

/** An empty store: one per Demo run, shared by all its Flights (keys carry the flightId). */
export const newRuleStore = (): RuleStore => ({ phaseStarts: new Map(), rules: new Map() });

/**
 * Runs every Rule on one Batch, as the processor does once the reorder buffer hands it the Batch
 * (ADR 0001), and returns the Alert events: sensor by sensor in sensors.yaml order, each sensor's
 * Rules in the processor's order. The value Rules run on present sensors, dropout on every expected
 * one. `rejectedCounts` are the sensors' corrupt readings, which ingest drops; the Demo has none.
 *
 * The processor keeps unwritten events pending in Valkey until DynamoDB has them; with nothing to
 * write, the events go straight back. Its peak events also carry the opening nominal for
 * DynamoDB's conditional write, which the Demo has no use for.
 */
export function detect(
  config: SensorsConfig,
  store: RuleStore,
  batch: Batch,
  rejectedCounts: Record<string, number> = {},
): AlertEvent[] {
  const { flightId, phase, second } = batch;
  // The earliest second seen in a Phase is its start, whatever the arrival order.
  const phaseKey = `${flightId}:${phase}`;
  const start = Math.min(store.phaseStarts.get(phaseKey) ?? second, second);
  store.phaseStarts.set(phaseKey, start);
  const events: AlertEvent[] = [];
  for (const sensorType of Object.keys(config.sensorTypes)) {
    const sensorId = `${batch.engineId}.${sensorType}`;
    const readings = batch.readings.filter((r) => r.sensorId === sensorId);
    const ctx = { flightId, sensorId, phase, secondsInPhase: second - start, second, corrupt: rejectedCounts[sensorId] ?? 0 };
    const toRun = { ...(readings.length > 0 ? VALUE_RULES : {}), dropout };
    for (const [name, rule] of Object.entries(toRun)) {
      const key = `${flightId}:${sensorId}:${name}`;
      const [state, raised] = rule(config, store.rules.get(key) ?? {}, readings, ctx);
      store.rules.set(key, state);
      events.push(...raised);
    }
  }
  return events;
}
