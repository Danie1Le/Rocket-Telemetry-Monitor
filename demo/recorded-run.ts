// The Recorded run (GLOSSARY.md): the fields the RECORDED panels need from the EKS run's committed
// results, read at build time. Only this extract ships, through the `virtual:recorded-run` module
// in vite.config.ts; the files themselves hold hostnames, URLs and pod names, so never import this
// file from src/.
import chaos from "../results/2026-11-30/chaos-081036.json" with { type: "json" };
import detection from "../results/2026-11-30/detection-092734.json" with { type: "json" };
import k6 from "../results/2026-11-30/sustained-075504-k6-summary.json" with { type: "json" };
import sustained from "../results/2026-11-30/sustained-075504.json" with { type: "json" };

/** Seconds from `start` (epoch seconds) to `t`, to 0.1 s. */
const since = (start: number) => (t: number) => Math.round((t - start) * 10) / 10;

/** The Rules in the processor's order (alerts.py: VALUE_RULES, then dropout), which RESULTS.md names them in. */
const RULE_ORDER = ["threshold", "rate_of_change", "drift", "flatline", "dropout"];

/** Python's statistics.median, which scripts/measure.py summarizes the detection runs with. */
function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

/**
 * measure.py's round(x, 1). toFixed rounds an exact binary tie up where Python rounds it to even;
 * test/recorded.test.ts checks the result against measure.py's own summary.
 */
const round1 = (x: number) => Number(x.toFixed(1));

/**
 * One Fault's detection times over the runs where it opened an Alert, as measure.py's `detection`
 * summarizes them: `opened` is the Alert's openedAt after the Fault began, `appeared` when GET
 * /alerts first showed it (seconds).
 */
function detectionOf(fault: string) {
  const rows = detection.rows.filter((r) => r.scenario === fault);
  const stat = (field: "opened" | "appeared", f: (v: number[]) => number) => round1(f(rows.map((r) => r[field])));
  return {
    fault,
    rules: [...new Set(rows.map((r) => r.rule))].sort((a, b) => RULE_ORDER.indexOf(a) - RULE_ORDER.indexOf(b)),
    runs: new Set(rows.map((r) => r.run)).size,
    openedMedian: stat("opened", median),
    openedMax: stat("opened", (v) => Math.max(...v)),
    appearedMedian: stat("appeared", median),
    appearedMax: stat("appeared", (v) => Math.max(...v)),
  };
}

const sustainedAt = since(sustained.start);
const chaosAt = since(chaos.start);

/** What the page gets of the Recorded run. Times are seconds from the start of each run's load. */
export const recordedRun = {
  sustained: {
    batchesPerSecond: Number(sustained.env.RATE),
    p95Ms: k6.metrics.http_req_duration["p(95)"],
    // k6 counts a request with http_req_failed = true as a "pass" of that Rate metric.
    failed: k6.metrics.http_req_failed.passes,
    dropped: k6.metrics.dropped_iterations.count,
    loadEnd: sustainedAt(sustained.loadEnd),
    samples: sustained.timeline.map(({ t, queue, ready }) => ({ t: sustainedAt(t), queue, ready })),
  },
  chaos: {
    loadEnd: chaosAt(chaos.loadEnd),
    samples: chaos.timeline.map(({ t, ready }) => ({ t: chaosAt(t), ready })),
    kills: chaos.kills.map(({ t }) => chaosAt(t)),
    storedReadings: chaos.stored.readings,
    expectedReadings: chaos.expected.readings,
    storedAlerts: chaos.stored.alerts.length,
    expectedAlerts: chaos.expected.alerts.length,
    missingAlerts: chaos.diff.missingAlerts.length,
    extraAlerts: chaos.diff.extraAlerts.length,
  },
  detection: {
    runs: detection.runs,
    faults: [...new Set(detection.rows.map((r) => r.scenario))].map(detectionOf),
  },
};

export type RecordedRun = typeof recordedRun;
