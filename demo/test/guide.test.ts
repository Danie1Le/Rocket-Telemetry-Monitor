import { describe, expect, it } from "vitest";
import { sensors } from "../src/config";
import { flightSeconds } from "../src/flight";
import { guidance } from "../src/guide";
import { advance, ASCENT, FAULT_BUTTONS, inject, startLive, type FaultButton, type Live } from "../src/live";
import { START } from "./flights";

/** A live Flight at `seconds` of flight time, with each button pressed at the time given. */
function at(seconds: number, presses: [FaultButton, number][] = []): Live {
  const live = startLive(START, "seed-1");
  for (const [button, pressed] of presses) {
    advance(live, pressed * 1000 - live.time);
    inject(live, button);
  }
  advance(live, seconds * 1000 - live.time);
  return live;
}

const SETTLING = "The sensors are settling into ascent: most Rules wait 5 s before they fire.";
const TRY_STUCK = "Try stuck on fuel_flow. The flatline Rule fires once it holds one value for 5 s.";
const TRY_DRIFT = "Try drift on vibration. The drift Rule fires once its 10 s mean stays off nominal for 5 s.";
const ANY = "Inject any Fault again, or wait for engine cutoff at T+160.0 s.";
const CUTOFF = "Engine cutoff: the Flight ends at T+180.0 s.";
const OVER = "Restart the Flight to try another Fault, or two at once.";

describe("guidance", () => {
  // The numbers are sensors.yaml's, and the automatic Faults' times.
  it.each([
    [40, SETTLING],
    [44.999, SETTLING],
    [45, "Next: spike on chamber_temp at T+48.0 s. The threshold Rule fires above 3,600 K."],
    [48, "Now: spike on chamber_temp. The threshold Rule fires above 3,600 K."],
    [50, "Next: dropout on tank_pressure at T+58.0 s. The dropout Rule fires once it is missing for 3 s."],
    [58, "Now: dropout on tank_pressure. The dropout Rule fires once it is missing for 3 s."],
    [63, TRY_STUCK],
    [148.999, TRY_STUCK],
    [160, CUTOFF],
    [179.999, CUTOFF],
    [180, OVER],
  ])("at T+%s s of an untouched Flight says %j", (seconds, line) => {
    expect(guidance(at(seconds))).toBe(line);
  });

  it("follows the Fault just injected, then suggests one not flown yet", () => {
    const stuck: [FaultButton, number][] = [["stuck", 70.4]];
    expect(guidance(at(70.5, stuck))).toMatch(/^Next: stuck on fuel_flow at T\+71\.0 s\. /);
    expect(guidance(at(71, stuck))).toMatch(/^Now: stuck on fuel_flow\. /);
    expect(guidance(at(81, stuck))).toBe(TRY_DRIFT);
  });

  it("follows the Fault that started last when several are active", () => {
    const both: [FaultButton, number][] = [["drift", 70], ["spike", 75]];
    expect(guidance(at(76, both))).toMatch(/^Now: spike /);
    expect(guidance(at(78, both))).toMatch(/^Now: drift /);
  });

  it("stops suggesting once every Fault has flown", () => {
    expect(guidance(at(110, FAULT_BUTTONS.map((b) => [b, 70])))).toBe(ANY);
  });

  it("never suggests a Fault that would run into engine cutoff, where the Rules wait again", () => {
    // stuck lasts 10 s, so pressed in second 149 it runs from 150 to 160; drift lasts 30 s.
    expect(guidance(at(149.999))).toBe(TRY_STUCK);
    expect(guidance(at(150))).toBe(ANY);
    expect(guidance(at(129.999, [["stuck", 70]]))).toBe(TRY_DRIFT);
    expect(guidance(at(130, [["stuck", 70]]))).toBe(ANY);
  });

  it("says so when an injected Fault comes too late in ascent for its Rule", () => {
    const TOO_LATE = "Engine cutoff comes before its Rule can fire. Fly again to see it.";
    const drift: [FaultButton, number][] = [["drift", 150]];
    expect(guidance(at(150.5, drift))).toBe(`Next: drift on vibration at T+151.0 s. ${TOO_LATE}`);
    expect(guidance(at(155, drift))).toBe(`Now: drift on vibration. ${TOO_LATE}`);
    expect(guidance(at(156, [["stuck", 155]]))).toBe(`Now: stuck on fuel_flow. ${TOO_LATE}`);
  });

  it("counts an Alert already open and kept open, and answers again when another Fault is added", () => {
    // Two drifts back to back: the first Alert closes as the second starts, too late to raise its own.
    expect(guidance(at(151, [["drift", 119], ["drift", 149]]))).toMatch(/^Now: drift on vibration\. Engine cutoff comes /);
    // A second dropout during the first extends its Alert.
    expect(guidance(at(103.5, [["dropout", 100], ["dropout", 102]]))).toMatch(/^Now: dropout .* fires once it is missing/);
    // Looking ahead changes nothing in the Flight itself.
    const live = at(100.5, [["drift", 100]]);
    const before = structuredClone(live);
    guidance(live);
    expect(live).toEqual(before);
  });

  it.each([
    ["spike", "threshold"],
    ["dropout", "dropout"],
    ["stuck", "flatline"],
    ["drift", "drift"],
  ] as const)("promises %s an Alert exactly when its Rule raises one, pressed in any second of ascent", { timeout: 60_000 }, (button, rule) => {
    const cutoff = flightSeconds(sensors) - sensors.phases.at(-1)!.durationSeconds;
    const wrong: string[] = [];
    const flown = at(ASCENT + 0.5);
    for (let pressed = ASCENT; pressed < cutoff; pressed++, advance(flown, 1000)) {
      const live = structuredClone(flown);
      const { sensor, startSecond: start, durationSeconds } = inject(live, button);
      const end = start + durationSeconds;
      const said = new Set<string>();
      for (; live.time < end * 1000 && live.time < flightSeconds(sensors) * 1000; advance(live, 500)) {
        const line = guidance(live);
        const now = live.time / 1000;
        const aboutIt = now < start ? `Next: ${button} on ${sensor} at T+${start}.0 s.` : `Now: ${button} on ${sensor}.`;
        if (line.startsWith(aboutIt)) said.add(line.includes(` ${rule} Rule fires `) ? "fires" : "does not");
      }
      advance(live, 1_000_000);
      const raised = live.alerts.some(
        (a) =>
          a.rule === rule &&
          a.sensorId === `engine-1.${sensor}` &&
          a.openedAt < (START + end) * 1000 &&
          (a.closedAt ?? Infinity) > (START + start) * 1000,
      );
      const truth = raised ? "fires" : "does not";
      // Before the Rules settle and after engine cutoff the line is about the Phase, not the Fault.
      if ([...said].some((claim) => claim !== truth)) wrong.push(`T+${pressed}: says ${[...said]}, ${truth}`);
      if (pressed >= 45) expect(said.size).toBe(1);
    }
    expect(wrong).toEqual([]);
  });
});
