// The page: draws the live Flight (src/live.ts) and wires its controls. All behaviour lives in the
// tested modules; this file only reads their state and writes the DOM.
import type { Alert } from "./alerts";
import { stripPath, yRange } from "./chart";
import { scenarios, sensors } from "./config";
import { flightSeconds, phaseAt } from "./flight";
import { advance, ASCENT, FAULT_BUTTONS, inject, restart, startLive, type Live } from "./live";

const SEED = "demo";
/** Flight seconds each strip chart shows. */
const WINDOW_MS = 30_000;
/** A strip chart's SVG box; the SVG stretches it to the plot's size. */
const W = 600;
const H = 100;
/** Readings further apart than 1.5 reading intervals are drawn as a gap. */
const GAP_MS = 1500 / sensors.rateHz;
const END_MS = flightSeconds(sensors) * 1000;
const number = new Intl.NumberFormat("en-US", { maximumSignificantDigits: 4 });
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

const $ = <T extends HTMLElement = HTMLElement>(selector: string) => document.querySelector<T>(selector)!;

/** A Flight whose ascent begins now on the Vehicle clock. */
const startNow = () => Math.floor(Date.now() / 1000) - ASCENT;
const live = startLive(startNow(), SEED);

const tPlus = (ms: number) => `T+${(ms / 1000).toFixed(1)} s`;
const unitOf = (sensorId: string) => sensors.sensorTypes[sensorId.slice(sensorId.indexOf(".") + 1)].unit;

// Phase bar: the whole Flight, with the Phases the live Flight skips hatched.
const phasebar = $("#phasebar");
const ascent = sensors.phases.findIndex((p) => p.name === "ascent");
const phaseSpans = sensors.phases.map(({ name, durationSeconds }, i) => {
  const span = document.createElement("span");
  span.textContent = name.replace("_", " ");
  span.style.width = `${(durationSeconds * 100_000) / END_MS}%`;
  if (i < ascent) span.className = "skipped";
  return span;
});
const marker = document.createElement("span");
marker.className = "now";
phasebar.append(...phaseSpans, marker);
phasebar.setAttribute("aria-valuemax", String(END_MS / 1000));

// One strip chart per engine-1 sensor.
const charts = Object.entries(sensors.sensorTypes).map(([sensor, { unit }]) => {
  const root = document.createElement("figure");
  root.className = "chart";
  root.innerHTML =
    `<figcaption><span>${sensor} <span class="muted">${unit}</span></span><span class="value"></span></figcaption>` +
    `<div class="plot"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">` +
    `<rect class="limits" x="0" width="${W}"/><path class="data"/></svg>` +
    `<span class="tick"></span><span class="tick"></span></div>`;
  $("#charts").append(root);
  const [max, min] = root.querySelectorAll<HTMLElement>(".tick");
  return {
    sensor,
    unit,
    sensorId: `engine-1.${sensor}`,
    root,
    value: root.querySelector<HTMLElement>(".value")!,
    limits: root.querySelector("rect")!,
    path: root.querySelector("path")!,
    max,
    min,
  };
});

// Controls.
const speedButtons = document.querySelectorAll<HTMLButtonElement>("[data-speed]");
for (const button of speedButtons) {
  button.addEventListener("click", () => {
    live.speed = Number(button.dataset.speed) as Live["speed"];
    for (const b of speedButtons) b.setAttribute("aria-pressed", String(b === button));
  });
}

const status = $("#status");
const faultButtons = FAULT_BUTTONS.map((name) => {
  const { sensor } = scenarios[name][0];
  const button = document.createElement("button");
  button.type = "button";
  button.innerHTML = `${name[0].toUpperCase()}${name.slice(1)} <small>${sensor}</small>`;
  button.addEventListener("click", () => {
    const { startSecond } = inject(live, name);
    status.textContent = `Injected ${name} on ${sensor} from ${tPlus(startSecond * 1000)}.`;
  });
  $("#faults").append(button);
  return button;
});

const alertList = $("#alerts");
/** Each shown Alert's list item and the markup it was last given. */
const items = new Map<string, { li: HTMLLIElement; html: string }>();
let shownAlerts: Alert[] = [];
let drawnSecond = -1;
let ended = false;

$("#restart").addEventListener("click", () => {
  restart(live, startNow());
  items.clear();
  alertList.replaceChildren();
  drawnSecond = -1;
  status.textContent = "New Flight, from the start of ascent.";
});

function draw(): void {
  const now = live.flight.start * 1000 + live.time;
  const at = phaseAt(sensors, Math.floor(live.time / 1000));
  $("#flight-id").textContent = live.flight.flightId;
  $("#clock").textContent = tPlus(live.time);
  $("#phase").textContent = at ? sensors.phases[at[0]].name.replace("_", " ") : "Flight complete";
  phaseSpans.forEach((span, i) => span.classList.toggle("current", at?.[0] === i));
  marker.style.left = `${(live.time / END_MS) * 100}%`;
  phasebar.setAttribute("aria-valuenow", String(Math.floor(live.time / 1000)));
  phasebar.setAttribute("aria-valuetext", `${tPlus(live.time)}, ${$("#phase").textContent}`);

  const isOver = live.time >= END_MS;
  if (isOver !== ended) {
    ended = isOver;
    for (const b of faultButtons) b.disabled = ended;
    if (ended) status.textContent = "Flight complete. Restart for a new one.";
  }

  // Reduced motion: the charts step once per flight second instead of scrolling smoothly.
  const second = Math.floor(live.time / 1000);
  if (!reducedMotion.matches || second !== drawnSecond) {
    drawnSecond = second;
    drawCharts(now);
  }
  drawAlerts();
}

function drawCharts(now: number): void {
  const from = now - WINDOW_MS;
  const recent = live.batches.filter((b) => b.second * 1000 >= from - 1000);
  const phase = live.batches.at(-1)?.phase ?? "ascent";
  for (const chart of charts) {
    const points = recent.flatMap((b) =>
      b.readings.filter((r) => r.sensorId === chart.sensorId && r.ts >= from && r.ts <= now),
    );
    const lim = sensors.sensorTypes[chart.sensor].phases[phase];
    const [lo, hi] = yRange(
      points.map((p) => p.value),
      lim,
    );
    const top = (v: number) => (hi - v) / (hi - lo);
    chart.path.setAttribute("d", stripPath(points, { from, span: WINDOW_MS, lo, hi, w: W, h: H }, GAP_MS));
    chart.limits.setAttribute("y", String(top(lim.max) * H));
    chart.limits.setAttribute("height", String((top(lim.min) - top(lim.max)) * H));
    chart.max.style.top = `${top(lim.max) * 100}%`;
    chart.max.textContent = `max ${number.format(lim.max)}`;
    chart.min.style.top = `${top(lim.min) * 100}%`;
    chart.min.textContent = `min ${number.format(lim.min)}`;
    const last = points.at(-1);
    chart.value.textContent =
      last && now - last.ts <= GAP_MS ? `${number.format(last.value)} ${chart.unit}` : "no reading";
    const open = live.alerts.filter((a) => a.sensorId === chart.sensorId && a.closedAt === undefined);
    chart.root.classList.toggle("critical", open.some((a) => a.severity === "critical"));
    chart.root.classList.toggle("warning", open.some((a) => a.severity === "warning"));
  }
}

/** Adds new Alerts at the top and rewrites only the items whose Alert changed, so the live region announces just those. */
function drawAlerts(): void {
  if (live.alerts === shownAlerts) return;
  shownAlerts = live.alerts;
  $("#no-alerts").hidden = live.alerts.length > 0;
  for (const alert of live.alerts) {
    let item = items.get(alert.alertKey);
    if (!item) {
      item = { li: document.createElement("li"), html: "" };
      items.set(alert.alertKey, item);
      alertList.prepend(item.li);
    }
    const html = alertHtml(alert);
    if (html !== item.html) {
      item.html = html;
      item.li.innerHTML = html;
      item.li.className = `${alert.severity} ${alert.closedAt === undefined ? "open" : "closed"}`;
    }
  }
}

function alertHtml(a: Alert): string {
  const start = live.flight.start * 1000;
  const peak = a.peakValue === null ? "no value" : `${number.format(a.peakValue)} ${unitOf(a.sensorId)}`;
  const closed = a.closedAt === undefined ? "" : ` · closed ${tPlus(a.closedAt - start)}`;
  return (
    `<span class="state">${a.closedAt === undefined ? "OPEN" : "CLOSED"}</span>` +
    `<p class="what"><span class="sev">${a.severity.toUpperCase()}</span> ${a.rule} · <span class="nowrap">${a.sensorId}</span></p>` +
    `<p class="muted">peak ${peak} · opened ${tPlus(a.openedAt - start)}${closed}, in your browser</p>`
  );
}

let last = performance.now();
function frame(t: number): void {
  // Capped, so a hidden tab pauses the Flight instead of jumping it ahead when it comes back.
  advance(live, Math.min(t - last, 250));
  last = t;
  draw();
  requestAnimationFrame(frame);
}
frame(last);
