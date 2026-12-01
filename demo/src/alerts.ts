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
    const prev = byKey.get(alertKey);
    // As `_write` does, a peak or close for an Alert never opened here creates nothing.
    if (event === "open") byKey.set(alertKey, { ...(fields as Omit<Opened, "event">), alertKey });
    else if (prev) byKey.set(alertKey, { ...prev, ...fields });
  }
  return [...byKey.values()];
}

/** Significant-digit formatting shared by the page's readings and Alert lines. */
export const number = new Intl.NumberFormat("en-US", { maximumSignificantDigits: 4 });

/** Flight time as the page shows it: `T+48.0 s`. */
export const tPlus = (ms: number) => `T+${(ms / 1000).toFixed(1)} s`;

/**
 * The Alert list's detail line. A dropout has no peak (`peakValue` null), so its own `detail`
 * stands in for one; times are flight time from `flightStartMs`.
 */
export function alertSummary(a: Alert, flightStartMs: number, unit: string): string {
  const what = a.peakValue === null ? a.detail : `peak ${number.format(a.peakValue)} ${unit}`;
  const closed = a.closedAt === undefined ? "" : ` · closed ${tPlus(a.closedAt - flightStartMs)}`;
  return `${what} · opened ${tPlus(a.openedAt - flightStartMs)}${closed}, in your browser`;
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
