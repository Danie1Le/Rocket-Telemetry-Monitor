import Ajv2020 from "ajv/dist/2020.js";
import { expect } from "vitest";
import { applyEvents } from "../src/alerts";
import { byFileName } from "../src/config";
import type { AlertEvent } from "../src/rules";

// Every contract, keyed by file name, so relative $refs such as common.schema.json#/... resolve
// the way the services' registries resolve them (simulator/src/simulator/contracts.py).
const schemas = import.meta.glob<object>("../../contracts/*.schema.json", {
  eager: true,
  import: "default",
});
const ajv = new Ajv2020({ allErrors: true });
for (const [name, schema] of Object.entries(byFileName(schemas, ""))) ajv.addSchema(schema, name);

/** Asserts that `data` satisfies the contract `ref`: a schema file name, optionally with a `#/$defs/...` fragment. */
export function expectValid(ref: string, data: unknown): void {
  const validate = ajv.getSchema(ref);
  if (!validate) throw new Error(`no contract ${ref}`);
  expect(validate(data), ajv.errorsText(validate.errors)).toBe(true);
}

/** The Alerts the events build, as the processor writes them to DynamoDB (alerts._write). */
export function storedAlerts(events: AlertEvent[]): unknown[] {
  return applyEvents([], events).map((alert) => ({ ...alert, ttl: Math.floor(alert.openedAt / 1000) + 7 * 86400 }));
}
