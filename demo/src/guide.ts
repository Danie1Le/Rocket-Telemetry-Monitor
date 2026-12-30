// The guidance line: one sentence on what the Flight does next or what to try, for a first visit.
import { scenarios, sensors, type Fault } from "./config";
import { flightSeconds, phaseStart } from "./flight";
import { fourDigits, tPlus } from "./format";
import { advance, ASCENT, FAULT_BUTTONS, type FaultButton, type Live } from "./live";
import type { AlertEvent } from "./rules";

const { threshold, dropout, flatline, drift } = sensors.rules;
const CUTOFF = phaseStart(sensors, "engine_cutoff");
const END = flightSeconds(sensors);
const spiked = sensors.sensorTypes[scenarios.spike[0].sensor];

/** The Rule each Fault is made for. */
const RULE: Record<FaultButton, AlertEvent["rule"]> = {
  spike: "threshold",
  dropout: "dropout",
  stuck: "flatline",
  drift: "drift",
};

/** When that Rule fires; "it" is the Fault's sensor. */
const FIRES: Record<FaultButton, string> = {
  spike: `The threshold Rule fires above ${fourDigits.format(spiked.phases.ascent.max)} ${spiked.unit}.`,
  dropout: `The dropout Rule fires once it is missing for ${dropout.missingSeconds} s.`,
  stuck: `The flatline Rule fires once it holds one value for ${flatline.unchangedSeconds} s.`,
  drift: `The drift Rule fires once its ${drift.windowSeconds} s mean stays off nominal for ${drift.sustainSeconds} s.`,
};

const buttonOf = (fault: Fault) => FAULT_BUTTONS.find((b) => scenarios[b][0].kind === fault.kind)!;

/** Each Fault's answer from `willFire`, and how many Faults its Flight had then: another can change it. */
const answers = new WeakMap<Fault, { faults: number; fires: boolean }>();

/**
 * Whether `fault` will have an Alert from its Rule, found by flying a copy of the Flight ahead until
 * it does or the Flight ends. The seed and Faults fix every Reading to come, so the copy sees the
 * same ones. Batches and Rule states are never changed once made, so copying their containers is enough.
 */
function willFire(live: Live, fault: Fault): boolean {
  const known = answers.get(fault);
  if (known?.faults === live.faults.length) return known.fires;
  const store = { phaseStarts: new Map(live.store.phaseStarts), rules: new Map(live.store.rules) };
  const ahead: Live = { ...live, store, batches: [...live.batches] };
  const start = fault.startSecond;
  const end = Math.min(start + fault.durationSeconds, END);
  const hasAlert = () =>
    ahead.alerts.some((a) => {
      if (a.rule !== RULE[buttonOf(fault)] || a.sensorId !== `engine-${fault.engine}.${fault.sensor}`) return false;
      const opened = a.openedAt / 1000 - live.flight.start;
      const closed = a.closedAt === undefined ? Infinity : a.closedAt / 1000 - live.flight.start;
      // Opened by this Fault, or open before it and kept open to its end.
      return (opened >= start && opened < end) || (opened < start && closed >= end && ahead.time >= end * 1000);
    });
  while (!hasAlert() && ahead.time < END * 1000) advance(ahead, 1000 / ahead.speed);
  const fires = hasAlert();
  answers.set(fault, { faults: live.faults.length, fires });
  return fires;
}

/**
 * The line for this moment of the Flight: the Fault under way or coming up, and whether its Rule
 * still has time to fire, else a Fault not flown yet that still fits before engine cutoff, where the
 * Rules wait out a new grace.
 */
export function guidance(live: Live): string {
  const now = live.time / 1000;
  if (now >= END) return "Restart the Flight to try another Fault, or two at once.";
  if (now >= CUTOFF) return `Engine cutoff: the Flight ends at ${tPlus(END * 1000)}.`;
  if (now < ASCENT + threshold.graceSeconds) {
    return `The sensors are settling into ascent: most Rules wait ${threshold.graceSeconds} s before they fire.`;
  }

  const byStart = [...live.faults].sort((a, b) => a.startSecond - b.startSecond);
  const active = byStart.filter((f) => f.startSecond <= now && now < f.startSecond + f.durationSeconds).at(-1);
  const next = byStart.find((f) => f.startSecond > now);
  const outcome = (fault: Fault) =>
    willFire(live, fault) ? FIRES[buttonOf(fault)] : "Engine cutoff comes before its Rule can fire. Fly again to see it.";
  if (active) return `Now: ${buttonOf(active)} on ${active.sensor}. ${outcome(active)}`;
  if (next) return `Next: ${buttonOf(next)} on ${next.sensor} at ${tPlus(next.startSecond * 1000)}. ${outcome(next)}`;

  const flown = new Set(live.faults.map(buttonOf));
  const untried = FAULT_BUTTONS.map((b) => scenarios[b][0]).find(
    (f) => !flown.has(buttonOf(f)) && Math.floor(now) + 1 + f.durationSeconds <= CUTOFF,
  );
  if (untried) return `Try ${buttonOf(untried)} on ${untried.sensor}. ${FIRES[buttonOf(untried)]}`;
  return `Inject any Fault again, or wait for engine cutoff at ${tPlus(CUTOFF * 1000)}.`;
}
