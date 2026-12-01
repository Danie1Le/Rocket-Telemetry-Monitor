// The Alert list: Alert events folded into Alerts, as the processor writes them to its alerts
// table (processor/src/processor/alerts.py, `_write`), minus the table's ttl.
import type { AlertEvent } from "./rules";

type Opened = Extract<AlertEvent, { event: "open" }>;

/** One Alert (contracts/alert.schema.json without ttl). No closedAt while it is open. */
export type Alert = Omit<Opened, "event"> & {
  /** `<openedAt>#<sensorId>#<rule>`: the table's sort key, unique per Alert in a Flight. */
  alertKey: string;
  closedAt?: number;
};

/**
 * The list after `events`, in opening order: an open adds an Alert, a peak or close updates the one
 * it names. Returns a new list, or `alerts` itself when there are no events, so a view can skip
 * redrawing an unchanged list.
 */
export function applyEvents(alerts: Alert[], events: AlertEvent[]): Alert[] {
  if (events.length === 0) return alerts;
  const byKey = new Map(alerts.map((a) => [a.alertKey, a]));
  for (const { event, ...fields } of events) {
    const alertKey = `${fields.openedAt}#${fields.sensorId}#${fields.rule}`;
    byKey.set(alertKey, event === "open" ? { ...(fields as Omit<Opened, "event">), alertKey } : { ...byKey.get(alertKey)!, ...fields });
  }
  return [...byKey.values()];
}
