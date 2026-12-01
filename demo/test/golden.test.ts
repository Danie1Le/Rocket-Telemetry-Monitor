// Golden test (ADR 0002): the processor's real Rules ran over each scenario's Flight from the real
// simulator, and the TypeScript port must raise exactly the same Alert events from the same Batches.
// The fixtures are generated, never committed: `npm run golden` writes them (CI does it before the
// tests), so they always come from the Python code in this checkout.
import { describe, expect, it } from "vitest";
import { scenarios, sensors } from "../src/config";
import { detect, newRuleStore } from "../src/detect";
import type { Batch } from "../src/flight";
import type { AlertEvent } from "../src/rules";
import { expectValid } from "./contracts";

interface Golden {
  flightId: string;
  batches: { batch: Batch; rejectedCounts: Record<string, number> }[];
  events: AlertEvent[];
}

const goldens: Record<string, Golden> = Object.fromEntries(
  Object.entries(import.meta.glob<Golden>("./golden/*.json", { eager: true, import: "default" })).map(
    ([path, golden]) => [path.slice(path.lastIndexOf("/") + 1, -".json".length), golden],
  ),
);

/** The Alerts the events build, as the processor writes them to DynamoDB (alerts._write). */
function storedAlerts(events: AlertEvent[]): unknown[] {
  const alerts = new Map<string, Record<string, unknown>>();
  for (const { event, ...fields } of events) {
    const alertKey = `${fields.openedAt}#${fields.sensorId}#${fields.rule}`;
    const ttl = Math.floor(fields.openedAt / 1000) + 7 * 86400;
    alerts.set(alertKey, event === "open" ? { ...fields, alertKey, ttl } : { ...alerts.get(alertKey), ...fields });
  }
  return [...alerts.values()];
}

describe("golden Alert events", () => {
  it("cover every scenario", () => {
    expect(Object.keys(goldens).sort(), "missing fixtures: run `npm run golden` (needs uv)").toEqual(
      Object.keys(scenarios).sort(),
    );
  });

  // Exact equality, no float tolerance: both sides do the same IEEE-754 double operations in the same
  // order, and the port mirrors the two places Python's arithmetic differs from naive JS (sum() and :g).
  it.each(Object.keys(scenarios))("%s: the TypeScript Rules raise the processor's events", (name) => {
    const golden = goldens[name];
    const store = newRuleStore();
    const events = golden.batches.flatMap(({ batch, rejectedCounts }) => detect(sensors, store, batch, rejectedCounts));
    expect(events).toStrictEqual(golden.events);
  });

  it.each(Object.keys(scenarios))("%s: Batches and Alerts satisfy their contracts", (name) => {
    const golden = goldens[name];
    for (const { batch } of golden.batches) expectValid("http-batch.schema.json", batch);
    for (const alert of storedAlerts(golden.events)) expectValid("alert.schema.json", alert);
  });
});
