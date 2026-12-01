// The geometry of the hand-drawn strip charts (no chart library: SPEC, "What it is").
import type { Limits } from "./config";
import type { Point } from "./rules";

/** A chart's SVG box; the SVG stretches it to the plot's size. */
export const W = 600;
export const H = 100;

/** A chart's box in SVG units, the flight time it spans (ms) and the values it spans. */
export interface View {
  from: number;
  span: number;
  lo: number;
  hi: number;
  w: number;
  h: number;
}

/**
 * SVG path data for `points` in time order. Consecutive points further apart than `gapMs` are not
 * joined, so a dropout shows as a hole in the line instead of a straight bridge across it.
 */
export function stripPath(points: Point[], view: View, gapMs: number): string {
  const { from, span, lo, hi, w, h } = view;
  const x = (ts: number) => +(((ts - from) / span) * w).toFixed(1);
  const y = (value: number) => +(h - ((value - lo) / (hi - lo)) * h).toFixed(1);
  return points
    .map((p, i) => `${i > 0 && p.ts - points[i - 1].ts <= gapMs ? "L" : "M"}${x(p.ts)} ${y(p.value)}`)
    .join("");
}

/** `points` as a step line for stripPath: each sampled value holds until the next sample, as a count of replicas does. */
export function steps(points: Point[]): Point[] {
  return points.flatMap((p, i) => (i === 0 ? [p] : [{ ts: p.ts, value: points[i - 1].value }, p]));
}

/** The values a chart spans: the Phase's [min, max] stretched to fit every value, plus a fifth of [min, max] each side. */
export function yRange(values: number[], { min, max }: Pick<Limits, "min" | "max">): [number, number] {
  const pad = (max - min) / 5;
  return [Math.min(min, ...values) - pad, Math.max(max, ...values) + pad];
}
