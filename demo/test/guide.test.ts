import { describe, expect, it } from "vitest";
import { guidance } from "../src/guide";
import { advance, FAULT_BUTTONS, inject, startLive, type FaultButton, type Live } from "../src/live";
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
});
