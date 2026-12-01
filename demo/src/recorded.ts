// The RECORDED panels' figures, in RESULTS.md's own words: computed from the Recorded run, never
// typed in (SPEC, "Recorded part"). test/recorded.test.ts holds each one to its RESULTS.md row.
import type { RecordedRun } from "../recorded-run";
import { sensors } from "./config";
import { count, seconds } from "./format";

/** The tag on every RECORDED panel. */
export const RECORDED_TAG = "RECORDED · EKS run 2026-11-30";

/**
 * Throughput, p95, failed and dropped. A load batch is one engine-second of every sensor type at
 * rateHz (load/batch.js), so readings/s is batches/s times that.
 */
export function sustainedFigures(s: RecordedRun["sustained"]): string[] {
  const readingsPerBatch = Object.keys(sensors.sensorTypes).length * sensors.rateHz;
  return [
    `${count.format(s.batchesPerSecond * readingsPerBatch)} readings/s`,
    `p95 ${s.p95Ms.toFixed(2)} ms`,
    `${s.failed} failed`,
    `${s.dropped} dropped`,
  ];
}

/** Stored vs expected readings items and alerts, and the processor pods killed. */
export function chaosFigures(c: RecordedRun["chaos"]): string[] {
  const { missingAlerts: missing, extraAlerts: extra } = c;
  return [
    `${count.format(c.storedReadings)} / ${count.format(c.expectedReadings)} stored readings items`,
    `${c.storedAlerts} / ${c.expectedAlerts} alerts`,
    missing + extra === 0 ? "none missing or extra" : `${missing} missing, ${extra} extra`,
    `${c.kills.length} processor pods force-deleted`,
  ];
}

/**
 * Per Fault: its Rules, worded as RESULTS.md does ("threshold and rate_of_change"), the runs that saw
 * an Alert, and median / max of openedAt and of GET /alerts
 * (as text, plus the GET /alerts numbers for the bars, so a Fault's bar and words come from one record).
 */
export function detectionFigures(d: RecordedRun["detection"]) {
  return d.faults.map((f) => ({
    fault: f.fault,
    rules: new Intl.ListFormat("en").format(f.rules),
    runs: f.runs === d.runs ? `${d.runs} runs` : `${f.runs} of ${d.runs} runs`,
    opened: `${seconds(f.openedMedian)} / ${seconds(f.openedMax)}`,
    appeared: `${seconds(f.appearedMedian)} / ${seconds(f.appearedMax)}`,
    appearedMedian: f.appearedMedian,
    appearedMax: f.appearedMax,
  }));
}
