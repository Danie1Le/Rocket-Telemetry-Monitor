// The guidance line: one sentence on what the Flight does next or what to try, for a first visit.
import { scenarios, sensors, type Fault } from "./config";
import { flightSeconds, phaseStart } from "./flight";
import { fourDigits, tPlus } from "./format";
import { ASCENT, FAULT_BUTTONS, type FaultButton, type Live } from "./live";

const { threshold, dropout, flatline, drift } = sensors.rules;
const CUTOFF = phaseStart(sensors, "engine_cutoff");
const END = flightSeconds(sensors);
const spiked = sensors.sensorTypes[scenarios.spike[0].sensor];

/** When the Rule each Fault is made for fires; "it" is the Fault's sensor. */
const FIRES: Record<FaultButton, string> = {
  spike: `The threshold Rule fires above ${fourDigits.format(spiked.phases.ascent.max)} ${spiked.unit}.`,
  dropout: `The dropout Rule fires once it is missing for ${dropout.missingSeconds} s.`,
  stuck: `The flatline Rule fires once it holds one value for ${flatline.unchangedSeconds} s.`,
  drift: `The drift Rule fires once its ${drift.windowSeconds} s mean stays off nominal for ${drift.sustainSeconds} s.`,
};

const buttonOf = (fault: Fault) => FAULT_BUTTONS.find((b) => scenarios[b][0].kind === fault.kind)!;

/**
 * The line for this moment of the Flight: the Fault under way or coming up, else a Fault not flown
 * yet that still fits before engine cutoff, where the Rules wait out a new grace.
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
  const line = (lead: string, fault: Fault, when = "") =>
    `${lead} ${buttonOf(fault)} on ${fault.sensor}${when}. ${FIRES[buttonOf(fault)]}`;
  if (active) return line("Now:", active);
  if (next) return line("Next:", next, ` at ${tPlus(next.startSecond * 1000)}`);

  const flown = new Set(live.faults.map(buttonOf));
  const untried = FAULT_BUTTONS.map((b) => scenarios[b][0]).find(
    (f) => !flown.has(buttonOf(f)) && Math.floor(now) + 1 + f.durationSeconds <= CUTOFF,
  );
  if (untried) return line("Try", untried);
  return `Inject any Fault again, or wait for engine cutoff at ${tPlus(CUTOFF * 1000)}.`;
}
