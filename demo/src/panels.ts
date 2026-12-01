// The RECORDED panels (SPEC, "Recorded part"): the EKS run of 2026-11-30 replayed exactly as
// saved (GLOSSARY.md, "Recorded run"). DOM only: the figures come from src/recorded.ts.
import run from "virtual:recorded-run";
import { number } from "./alerts";
import { H, steps, stripPath, W } from "./chart";
import type { Point } from "./rules";
import { chaosFigures, detectionFigures, RECORDED_TAG, sustainedFigures } from "./recorded";

const RESULTS = "https://github.com/Danie1Le/Rocket-Telemetry-Monitor/blob/main/RESULTS.md";

type Sample = { t: number; ready: number };

/** Maps run seconds in [0, end] across the SVG box. */
const xOf = (end: number) => (t: number) => +((t / end) * W).toFixed(1);

/** Ready processor replicas as sampled: a count that holds until the next sample. */
const readySteps = (samples: Sample[]) => steps(samples.map((s) => ({ ts: s.t, value: s.ready })));

/**
 * A titled plot of `points` (ts in run seconds) over [0, end], with the value range in the title
 * (the plot has no value axis, so a drop to 0 would otherwise read as a drop to 1), and extra
 * marks under the line. `label` is the chart's text alternative.
 */
function plot(title: string, points: Point[], end: number, label: string, marks: string): string {
  const values = points.map((p) => p.value);
  const hi = Math.max(...values);
  // A little room above the max and below 0, so the stroke is not clipped at the edges.
  const d = stripPath(points, { from: 0, span: end, lo: -hi / 20, hi: hi * 1.1, w: W, h: H }, Infinity);
  return (
    `<p class="small muted">${title} <span class="nowrap">(${number.format(Math.min(...values))} to ${number.format(hi)})</span></p>` +
    `<div class="plot"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${label}">` +
    `${marks}<path class="data" d="${d}"/></svg></div>`
  );
}

/** A full-height line at each x, styled by `cls`: where the load stopped, or each pod killed. */
const lines = (cls: string, xs: number[]) => `<path class="${cls}" d="${xs.map((x) => `M${x} 0V${H}`).join("")}"/>`;

/** The time axis under a run's plots: 0 s, and the load's end over its dashed line. */
const axis = (loadEnd: number, end: number) =>
  `<p class="axis" style="padding-right:${(100 - (loadEnd / end) * 100).toFixed(1)}%">` +
  `<span>0 s</span><span>load ends, ${Math.round(loadEnd)} s</span></p>`;

const figureList = (figures: string[]) => `<ul class="figures">${figures.map((f) => `<li>${f}</li>`).join("")}</ul>`;

const range = (values: number[]) => `between ${Math.min(...values)} and ${Math.max(...values)}`;

/** A panel's frame: the tag, its title, the body and a link to its RESULTS.md row. */
const panel = (id: string, title: string, body: string, anchor: string) =>
  `<article class="panel rec" aria-labelledby="${id}"><p class="tag">${RECORDED_TAG}</p><h3 id="${id}">${title}</h3>` +
  `${body}<p class="small"><a href="${RESULTS}#${anchor}">RESULTS.md#${anchor}</a></p></article>`;

function sustainedPanel(): string {
  const { samples, loadEnd } = run.sustained;
  const end = samples.at(-1)!.t;
  const loadEndLine = lines("load-end", [xOf(end)(loadEnd)]);
  const queue = samples.map((s) => ({ ts: s.t, value: s.queue }));
  const peak = number.format(Math.max(...samples.map((s) => s.queue)));
  const queueLabel = `Queue depth: ${samples[0].queue} at the start, a peak of ${peak}, ${samples.at(-1)!.queue} at the end.`;
  const readyLabel = `Ready processor replicas, ${range(samples.map((s) => s.ready))}.`;
  const body =
    plot("Queue depth, messages", queue, end, queueLabel, loadEndLine) +
    plot("Ready processor replicas", readySteps(samples), end, readyLabel, loadEndLine) +
    axis(loadEnd, end) +
    figureList(sustainedFigures(run.sustained));
  return panel("rec-sustained", `Sustained, ${Math.round(loadEnd / 60)} min`, body, "eks-throughput");
}

function chaosPanel(): string {
  const { samples, kills, loadEnd } = run.chaos;
  const end = samples.at(-1)!.t;
  const x = xOf(end);
  const label =
    `Ready processor replicas, ${range(samples.map((s) => s.ready))}, while ${kills.length} processor pods ` +
    `were force-deleted between ${Math.round(kills[0])} s and ${Math.round(kills.at(-1)!)} s.`;
  const title = "Ready processor replicas; a red tick is a processor pod force-deleted";
  const body =
    plot(title, readySteps(samples), end, label, lines("load-end", [x(loadEnd)]) + lines("kills", kills.map(x))) +
    axis(loadEnd, end) +
    figureList(chaosFigures(run.chaos));
  return panel("rec-chaos", "Chaos", body, "eks-chaos");
}

function detectionPanel(): string {
  const figures = detectionFigures(run.detection);
  const end = Math.max(...figures.map((f) => f.appearedMax));
  const x = xOf(end);
  // The bars are aria-hidden: the line under each says the same in words.
  const rows = figures.map(({ fault, rules, runs, opened, appeared, appearedMedian: median, appearedMax: max }) => {
    return (
      `<li><p><span class="mono">${fault}</span> <span class="muted small">${rules.join(", ")} · ${runs}</span></p>` +
      `<svg viewBox="0 0 ${W} 10" preserveAspectRatio="none" aria-hidden="true">` +
      `<rect width="${x(median)}" height="10"/><path d="M${x(median)} 5H${x(max)}M${x(max)} 0V10"/></svg>` +
      `<p class="mono small">in GET /alerts ${appeared} ` +
      `<span class="muted nowrap">· openedAt ${opened}</span></p></li>`
    );
  });
  const body =
    `<p class="small muted">Median / max seconds from each Fault until GET /alerts showed its Alert, over ${run.detection.runs} runs. ` +
    `The bar is the median, the whisker the max.</p>` +
    `<ul class="detect">${rows.join("")}</ul><p class="axis"><span>0 s</span><span>${end.toFixed(1)} s</span></p>`;
  return panel("rec-detection", "Detection time per Fault", body, "eks-detection");
}

/** Fills `root` with the three RECORDED panels. */
export function drawRecorded(root: HTMLElement): void {
  root.innerHTML = sustainedPanel() + chaosPanel() + detectionPanel();
}
