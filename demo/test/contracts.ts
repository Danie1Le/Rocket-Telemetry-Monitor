import Ajv2020 from "ajv/dist/2020.js";
import { expect } from "vitest";
import type { AlertEvent } from "../src/rules";

// Every contract, keyed by file name, so relative $refs such as common.schema.json#/... resolve
// the way the services' registries resolve them (simulator/src/simulator/contracts.py).
const schemas = import.meta.glob<object>("../../contracts/*.schema.json", {
  eager: true,
  import: "default",
});
const ajv = new Ajv2020({ allErrors: true });
for (const [path, schema] of Object.entries(schemas)) {
  ajv.addSchema(schema, path.slice(path.lastIndexOf("/") + 1));
}

/** Asserts that `data` satisfies the contract `ref`: a schema file name, optionally with a `#/$defs/...` fragment. */
export function expectValid(ref: string, data: unknown): void {
  const validate = ajv.getSchema(ref);
  if (!validate) throw new Error(`no contract ${ref}`);
  expect(validate(data), ajv.errorsText(validate.errors)).toBe(true);
}

/** The Alerts the events build, as the processor writes them to DynamoDB (alerts._write). */
export function storedAlerts(events: AlertEvent[]): unknown[] {
  const alerts = new Map<string, Record<string, unknown>>();
  for (const { event, ...fields } of events) {
    const alertKey = `${fields.openedAt}#${fields.sensorId}#${fields.rule}`;
    const ttl = Math.floor(fields.openedAt / 1000) + 7 * 86400;
    alerts.set(alertKey, event === "open" ? { ...fields, alertKey, ttl } : { ...alerts.get(alertKey), ...fields });
  }
  return [...alerts.values()];
}
