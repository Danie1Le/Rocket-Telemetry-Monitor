// The live Flight behind "LIVE IN YOUR BROWSER": steps the simulator, the injected Faults and the
// Rules in flight time. Pure apart from mutating its own state; the page feeds it wall-clock time.
import { applyEvents, type Alert } from "./alerts";
import { scenarios, sensors, type Fault } from "./config";
import { detect, newRuleStore, type RuleStore } from "./detect";
import { applyFaults } from "./faults";
import { flightSeconds, makeBatch, phaseStart, startFlight, type Batch, type Flight } from "./flight";

/** Seconds from a Flight's start to ascent. The live Flight skips pre_launch and ignition: the Rules wait out their grace anyway. */
export const ASCENT = phaseStart(sensors, "ascent");

/** The Fault buttons. Each injects the Fault of scenarios/<button>.yaml: same engine-1 sensor, kind and duration. */
export const FAULT_BUTTONS = ["spike", "dropout", "stuck", "drift"] as const;
export type FaultButton = (typeof FAULT_BUTTONS)[number];

/** The Faults every live Flight starts with: a button's scenario, `after` seconds after ascent begins. */
export const AUTOMATIC_FAULTS: readonly { button: FaultButton; after: number }[] = [
  { button: "spike", after: 8 },
  { button: "dropout", after: 18 },
];

/**
 * When a link's Fault starts (src/link.ts), in seconds from the Flight's start: early, but late
 * enough that no Rule's grace hides or delays its Alerts, and in the gap between the automatic
 * Faults, so it never merges with one. test/link.test.ts holds both for every button.
 */
export const LINK_FAULT_START = ASCENT + 12;

/** One running Flight and everything the page shows of it. */
export interface Live {
  /** Seeds every Flight of this run, restarts included. */
  seed: string;
  flight: Flight;
  /** Faults applied to its Batches; startSecond counts from the Flight's start. */
  faults: Fault[];
  store: RuleStore;
  /** Every Batch made so far, in second order. The last one's later Readings are still in the future. */
  batches: Batch[];
  alerts: Alert[];
  /** Flight time: milliseconds since the Flight's start. */
  time: number;
  /** Flight seconds per wall-clock second. */
  speed: 1 | 4;
  /** How many of `batches` the Rules have run on: each Batch once its second is complete. */
  detected: number;
}

/**
 * A Flight starting at epoch second `start`, at the beginning of ascent, with the two automatic
 * Faults (AUTOMATIC_FAULTS).
 */
export function startLive(start: number, seed: string, speed: Live["speed"] = 1): Live {
  return {
    seed,
    flight: startFlight(start, seed),
    faults: AUTOMATIC_FAULTS.map(({ button, after }) => scenarioFault(button, ASCENT + after)),
    store: newRuleStore(),
    batches: [],
    alerts: [],
    time: ASCENT * 1000,
    speed,
    detected: 0,
  };
}

/** Replaces `live` with a new Flight from epoch second `start`, keeping its seed and speed. */
export function restart(live: Live, start: number): void {
  Object.assign(live, startLive(start, live.seed, live.speed));
}

/**
 * Runs `wallMs` of wall-clock time at the current speed: makes each Batch as its second begins and
 * runs the Rules on it once the second is complete, as the processor does with a whole Batch.
 * Flight time never runs backwards, and stops at the end of the Flight.
 */
export function advance(live: Live, wallMs: number): void {
  const end = flightSeconds(sensors) * 1000;
  live.time = Math.min(live.time + Math.max(wallMs, 0) * live.speed, end);
  const { flight } = live;
  for (let offset = ASCENT + live.batches.length; offset * 1000 <= live.time && offset * 1000 < end; offset++) {
    const batch = makeBatch(sensors, flight, 1, flight.start + offset)!;
    live.batches.push(applyFaults(sensors, live.faults, flight, batch));
  }
  for (; live.detected < live.batches.length; live.detected++) {
    const batch = live.batches[live.detected];
    if ((batch.second - flight.start + 1) * 1000 > live.time) break;
    live.alerts = applyEvents(live.alerts, detect(sensors, live.store, batch));
  }
}

/** Injects a button's Fault, by default from the next second, whose Batch is not made yet, and returns it. */
export function inject(live: Live, button: FaultButton, startSecond = Math.floor(live.time / 1000) + 1): Fault {
  const fault = scenarioFault(button, startSecond);
  live.faults.push(fault);
  return fault;
}

function scenarioFault(scenario: FaultButton, startSecond: number): Fault {
  return { ...scenarios[scenario][0], startSecond };
}
