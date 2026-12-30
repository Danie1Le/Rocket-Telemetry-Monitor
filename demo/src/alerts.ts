// The Alert list: Alert events folded into Alerts, as the processor writes them to its alerts
// table (processor/src/processor/alerts.py, `_write`), minus the table's ttl.
import { fourDigits, tPlus } from "./format";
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
    const prev = byKey.get(alertKey);
    // As `_write` does, a peak or close for an Alert never opened here creates nothing.
    if (event === "open") byKey.set(alertKey, { ...(fields as Omit<Opened, "event">), alertKey });
    else if (prev) byKey.set(alertKey, { ...prev, ...fields });
  }
  return [...byKey.values()];
}

/**
 * The Alert list's two lines: why the Rule fired, in its own words (`detail`), then the peak and
 * times. A dropout has no peak (`peakValue` null); times are flight time from `flightStartMs`.
 */
export function alertLines(a: Alert, flightStartMs: number, unit: string): [why: string, record: string] {
  const peak = a.peakValue === null ? "" : `peak ${fourDigits.format(a.peakValue)} ${unit} · `;
  const closed = a.closedAt === undefined ? "" : ` · closed ${tPlus(a.closedAt - flightStartMs)}`;
  return [a.detail, `${peak}opened ${tPlus(a.openedAt - flightStartMs)}${closed}, in your browser`];
}

/** The phone's one line under the Fault buttons: the last Alert to open, naming its sensor as those buttons do, and its state. */
export function latestLine(alerts: Alert[]): string {
  const a = alerts.at(-1);
  if (!a) return "No Alerts yet.";
  return `Latest Alert: ${a.rule} on ${a.sensorId.split(".")[1]}, ${a.closedAt === undefined ? "open" : "closed"}`;
}

/**
 * The Flight's Alerts for the end panel, in opening order. Those of one Rule on one sensor share a
 * row (its first Alert) that gives each opening time, so the panel stays short however many there are.
 */
export function raised(alerts: Alert[], flightStartMs: number): { alert: Alert; times: string }[] {
  const rows = new Map<string, { alert: Alert; times: string }>();
  for (const alert of alerts) {
    const key = `${alert.sensorId}#${alert.rule}`;
    const time = tPlus(alert.openedAt - flightStartMs);
    const row = rows.get(key);
    if (row) row.times += `, ${time}`;
    else rows.set(key, { alert, times: time });
  }
  return [...rows.values()];
}

/**
 * Screen-reader lines for what changed between two lists: one per Alert opened or closed, none
 * for a peak moving, so a live region does not re-read an Alert every time its peak rises.
 */
export function announcements(prev: Alert[], next: Alert[]): string[] {
  const before = new Map(prev.map((a) => [a.alertKey, a]));
  const lines: string[] = [];
  for (const a of next) {
    const was = before.get(a.alertKey);
    const verb = !was ? "opened" : was.closedAt === undefined && a.closedAt !== undefined ? "closed" : null;
    if (verb) lines.push(`${a.severity} ${a.rule} Alert ${verb} on ${a.sensorId}`);
  }
  return lines;
}
