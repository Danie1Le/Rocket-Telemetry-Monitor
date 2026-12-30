// The page: draws the live Flight (src/live.ts) and wires its controls. All behaviour lives in the
// tested modules; this file only reads their state and writes the DOM.
import { alertLines, announcements, latestLine, raised, type Alert } from "./alerts";
import { H, stripPath, W, yRange } from "./chart";
import { scenarios, sensors } from "./config";
import { flightSeconds, phaseAt, phaseStart } from "./flight";
import { fourDigits, tPlus } from "./format";
import { guidance } from "./guide";
import { parseLink } from "./link";
import {
  advance,
  ASCENT,
  AUTOMATIC_FAULTS,
  FAULT_BUTTONS,
  inject,
  LINK_FAULT_START,
  restart,
  startLive,
  type FaultButton,
  type Live,
} from "./live";
import { drawRecorded } from "./panels";

const SEED = "demo";
/** Flight seconds each strip chart shows. */
const WINDOW_MS = 30_000;
/** Readings further apart than 1.5 reading intervals are drawn as a gap. */
const GAP_MS = 1500 / sensors.rateHz;
const END_MS = flightSeconds(sensors) * 1000;
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

const $ = <T extends HTMLElement = HTMLElement>(selector: string) => document.querySelector<T>(selector)!;

/** A Flight whose ascent begins now on the Vehicle clock. */
const startNow = () => Math.floor(Date.now() / 1000) - ASCENT;
const live = startLive(startNow(), SEED);

const unitOf = (sensorId: string) => sensors.sensorTypes[sensorId.slice(sensorId.indexOf(".") + 1)].unit;

// Phase bar: the whole Flight, with the Phases the live Flight skips hatched.
const phasebar = $("#phasebar");
/** Labels for a phone, where a full name would not fit its segment. */
const SHORT_LABELS: Record<string, string> = { pre_launch: "pre", ignition: "ign", engine_cutoff: "cutoff" };
const phaseNames = sensors.phases.map((p) => p.name.replace("_", " "));
const phaseSpans = sensors.phases.map(({ name, durationSeconds }, i) => {
  const span = document.createElement("span");
  span.dataset.short = SHORT_LABELS[name] ?? name;
  span.dataset.full = phaseNames[i];
  span.title = phaseNames[i];
  span.style.width = `${(durationSeconds * 100_000) / END_MS}%`;
  if (phaseStart(sensors, name) < ASCENT) span.className = "skipped";
  return span;
});
const marker = document.createElement("span");
marker.className = "now";
phasebar.append(...phaseSpans, marker);
phasebar.setAttribute("aria-valuemax", String(END_MS / 1000));
// A label that still overflows its segment is hidden, never shown as a fragment.
new ResizeObserver(() => {
  for (const span of phaseSpans) span.classList.toggle("unlabelled", span.scrollWidth > span.clientWidth);
}).observe(phasebar);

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
function setSpeed(speed: Live["speed"]): void {
  live.speed = speed;
  for (const b of speedButtons) b.setAttribute("aria-pressed", String(Number(b.dataset.speed) === speed));
}
for (const button of speedButtons) {
  button.addEventListener("click", () => setSpeed(Number(button.dataset.speed) as Live["speed"]));
}

$("#rate").textContent = String(sensors.rateHz);
$("#automatic").textContent = AUTOMATIC_FAULTS.map(
  ({ button, after }) => `${scenarios[button][0].sensor} ${button} at ascent +${after} s`,
).join(", ");

const status = $("#status");
function injectFault(name: FaultButton, at?: number): void {
  const { sensor, startSecond } = inject(live, name, at);
  status.textContent = `Injected ${name} on ${sensor} from ${tPlus(startSecond * 1000)}.`;
}
const faultButtons = FAULT_BUTTONS.map((name) => {
  const { sensor } = scenarios[name][0];
  const button = document.createElement("button");
  button.type = "button";
  button.innerHTML = `${name[0].toUpperCase()}${name.slice(1)} <small>${sensor}</small>`;
  button.addEventListener("click", () => {
    if (!ended) injectFault(name);
  });
  $("#faults").append(button);
  return button;
});

const alertList = $("#alerts");
const announce = $("#announce");
const guide = $("#guide");
const latest = $("#latest");
/** Each shown Alert's list item and the markup it was last given. */
const items = new Map<string, { li: HTMLLIElement; html: string }>();
let shownAlerts: Alert[] = [];
let drawnSecond = -1;
let ended = false;

function newFlight(): void {
  restart(live, startNow());
  items.clear();
  alertList.replaceChildren();
  shownAlerts = [];
  announce.textContent = "";
  drawnSecond = -1;
  status.textContent = "New Flight, from the start of ascent.";
  run();
}

const restartButton = $("#restart");
restartButton.addEventListener("click", newFlight);
$("#fly-again").addEventListener("click", () => {
  newFlight();
  // The panel closes with the button in it; keep the keyboard on the one that does the same.
  restartButton.focus();
});

function draw(): void {
  const now = live.flight.start * 1000 + live.time;
  const at = phaseAt(sensors, Math.floor(live.time / 1000));
  $("#flight-id").textContent = live.flight.flightId;
  $("#clock").textContent = tPlus(live.time);
  $("#phase").textContent = at ? phaseNames[at[0]] : "Flight complete";
  phaseSpans.forEach((span, i) => span.classList.toggle("current", at?.[0] === i));
  marker.style.left = `${(live.time / END_MS) * 100}%`;
  phasebar.setAttribute("aria-valuenow", String(Math.floor(live.time / 1000)));
  phasebar.setAttribute("aria-valuetext", `${tPlus(live.time)}, ${$("#phase").textContent}`);

  const line = guidance(live);
  if (guide.textContent !== line) guide.textContent = line;

  const isOver = live.time >= END_MS;
  if (isOver !== ended) {
    ended = isOver;
    // aria-disabled, not disabled, which would drop the keyboard's focus as the Flight ends.
    for (const b of faultButtons) b.setAttribute("aria-disabled", String(ended));
    if (ended) drawEnd();
    $("#flight-end").hidden = !ended;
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
    chart.max.textContent = `max ${fourDigits.format(lim.max)}`;
    chart.min.style.top = `${top(lim.min) * 100}%`;
    chart.min.textContent = `min ${fourDigits.format(lim.min)}`;
    const last = points.at(-1);
    chart.value.textContent =
      last && now - last.ts <= GAP_MS ? `${fourDigits.format(last.value)} ${chart.unit}` : "no reading";
    const open = live.alerts.filter((a) => a.sensorId === chart.sensorId && a.closedAt === undefined);
    chart.root.classList.toggle("critical", open.some((a) => a.severity === "critical"));
    chart.root.classList.toggle("warning", open.some((a) => a.severity === "warning"));
  }
}

/** Fills the end panel. Only the status line is announced, and focus stays where it is. */
function drawEnd(): void {
  const count = `${live.alerts.length} ${live.alerts.length === 1 ? "Alert" : "Alerts"} raised`;
  status.textContent = `Flight complete. ${count}.`;
  $("#raised-count").textContent = `${count} in your browser.`;
  $("#raised").innerHTML = raised(live.alerts, live.flight.start * 1000)
    .map(({ alert, times }) => `<li class="${alert.severity}">${whatHtml(alert)}<p class="muted">opened ${times}</p></li>`)
    .join("");
}

/** Adds new Alerts at the top and rewrites only the items whose Alert changed, so the list is not re-read; opens and closes are announced through #announce. */
function drawAlerts(): void {
  if (live.alerts === shownAlerts) return;
  const lines = announcements(shownAlerts, live.alerts);
  if (lines.length > 0) announce.textContent = lines.join(". ");
  shownAlerts = live.alerts;
  $("#no-alerts").hidden = live.alerts.length > 0;
  latest.textContent = latestLine(live.alerts);
  const last = live.alerts.at(-1);
  latest.className = `small ${last && last.closedAt === undefined ? last.severity : "muted"}`;
  for (const alert of live.alerts) {
    let item = items.get(alert.alertKey);
    if (!item) {
      item = { li: document.createElement("li"), html: "" };
      items.set(alert.alertKey, item);
      alertList.prepend(item.li);
    }
    const [why, record] = alertLines(alert, live.flight.start * 1000, unitOf(alert.sensorId));
    const html = alertHtml(alert);
    if (html + why + record !== item.html) {
      item.html = html + why + record;
      item.li.innerHTML = html;
      item.li.querySelector(".why")!.textContent = why;
      item.li.querySelector(".muted")!.textContent = record;
      item.li.className = `${alert.severity} ${alert.closedAt === undefined ? "open" : "closed"}`;
    }
  }
}

const whatHtml = (a: Alert) =>
  `<p class="what"><span class="sev">${a.severity.toUpperCase()}</span> ${a.rule} · <span class="nowrap">${a.sensorId}</span></p>`;

function alertHtml(a: Alert): string {
  return (
    `<span class="state">${a.closedAt === undefined ? "OPEN" : "CLOSED"}</span>` +
    whatHtml(a) +
    `<p class="why"></p>` +
    `<p class="muted"></p>`
  );
}

drawRecorded($("#recorded"));

// A link's Fault is for the Flight it opens; a new Flight keeps only the speed.
const link = parseLink(location.search);
if (link.speed) setSpeed(link.speed);
if (link.fault) injectFault(link.fault, LINK_FAULT_START);

let last = 0;
let nextFrame = 0;
function frame(t: number): void {
  // Capped, so a hidden tab pauses the Flight instead of jumping it ahead when it comes back.
  advance(live, Math.min(t - last, 250));
  last = t;
  draw();
  // Nothing moves once the Flight is over: no more frames until the next one.
  if (!ended) nextFrame = requestAnimationFrame(frame);
}

/** Starts the loop from now, replacing the one a Flight in progress already has. */
function run(): void {
  cancelAnimationFrame(nextFrame);
  last = performance.now();
  frame(last);
}
run();
