// Port of processor/src/processor/rules.py: the Rules as pure functions over one sensor's Readings
// for one second. The golden tests hold it to the Python (ADR 0002), so it keeps the Python's
// structure, state fields, event shapes and detail strings.
import type { Limits, PhaseName, SensorsConfig, Severity } from "./config";
import type { Reading } from "./flight";

/** What a Rule knows about the Batch it runs on. */
export interface Context {
  flightId: string;
  sensorId: string;
  phase: PhaseName;
  /** Seconds since the Phase began; no Alert opens within the Rule's grace. */
  secondsInPhase: number;
  /** The Batch's epoch second. */
  second: number;
  /** The sensor's corrupt readings in the Batch (rejectedCounts), 0 if none. */
  corrupt: number;
}

/**
 * One Rule's state for one Flight and sensor; start with {}. JSON-serialisable, like the Valkey
 * value it ports: a key absent from the Python dict is undefined here.
 */
export interface RuleState {
  lastTs?: number;
  lastValue?: number;
  lastInGrace?: boolean;
  openedAt?: number;
  peakValue?: number;
  /** The opening Phase's nominal: the peak is the value furthest from it. */
  nominal?: number;
  runStart?: number;
  /** An open Alert's normal readings so far: [first ts, last ts]. Over if it ends before lastTs. */
  normalRun?: [number, number];
  /** drift's per-second [second, sum, count] buckets. */
  window?: [number, number, number][];
  /** dropout's last Batch second, and the first second of the current missing run. */
  lastSecond?: number;
  missingFrom?: number;
}

type RuleName = "threshold" | "rate_of_change" | "drift" | "dropout" | "flatline";

interface AlertKey {
  flightId: string;
  sensorId: string;
  rule: RuleName;
}

/**
 * What a Rule raises. An open holds the Alert's fields (contracts/alert.schema.json) except
 * alertKey and ttl. A peak holds the Alert's key and its new peakValue: at most one per call, never
 * with a close. A close holds the key, closedAt and the final peakValue.
 */
export type AlertEvent =
  | (AlertKey & {
      event: "open";
      severity: Severity;
      phase: PhaseName;
      openedAt: number;
      peakValue: number | null;
      detail: string;
    })
  | (AlertKey & { event: "peak"; openedAt: number; peakValue: number })
  | (AlertKey & { event: "close"; openedAt: number; closedAt: number; peakValue: number | null });

/** The part of a Reading a Rule looks at. */
export type Point = Pick<Reading, "ts" | "value">;

/**
 * A Rule: (config, state, one sensor's Readings from one Batch, ctx) -> [new state, events]. The
 * state passed in is never changed. A reading at or before the last one seen (lastTs) is skipped,
 * so a redelivered or late second can't reopen or close an Alert; dropout does the same per second.
 *
 * A threshold or rate_of_change Alert closes once its readings have been normal for normalSeconds;
 * drift and flatline, which already look back over seconds, close on the first normal reading.
 * closedAt is when the sensor returned to normal, not when the wait ended. The wait is measured in
 * reading time, and only an abnormal reading restarts it: a missing second does not, and counts
 * towards it. A Phase change ends it at once. An Alert still waiting when its Flight ends, or when
 * its sensor goes silent or sends only corrupt readings for good, stays open.
 */
export type Rule = (config: SensorsConfig, state: RuleState, readings: Point[], ctx: Context) => [RuleState, AlertEvent[]];

/** The Phase's limits merged with the Rule's settings, as in rules.py's `lim`. */
type Lim = Limits & {
  unit: string;
  graceSeconds: number;
  normalSeconds?: number;
  windowSeconds?: number;
  sustainSeconds?: number;
  unchangedSeconds?: number;
};
/** An offence's [detail, openedAt], or null when the reading is normal. */
type Found = [string, number] | null;

/**
 * Fires while a value is outside the Phase's [min, max]. Closes once the value has been back inside
 * for normalSeconds.
 */
export const threshold: Rule = (config, state, readings, ctx) =>
  evaluate("threshold", config, state, readings, ctx, outsideLimits);

/**
 * Fires when |delta value| / delta t between consecutive readings exceeds maxRatePerSec. Closes once
 * the rate has been normal and the value back inside [min, max] for normalSeconds, so a spike's jump
 * up and jump back down are one anomaly, not two.
 */
export const rateOfChange: Rule = (config, state, readings, ctx) =>
  evaluate("rate_of_change", config, state, readings, ctx, tooFast);

/**
 * Fires when the mean over windowSeconds stays more than driftTolerance from the Phase's nominal
 * for sustainSeconds. Opens at the first reading of that run.
 */
export const drift: Rule = (config, state, readings, ctx) => evaluate("drift", config, state, readings, ctx, drifting);

/**
 * Fires when a value stays exactly equal for unchangedSeconds. Noise is always > 0, so normal
 * readings never repeat. Opens at the first reading of the run.
 */
export const flatline: Rule = (config, state, readings, ctx) =>
  evaluate("flatline", config, state, readings, ctx, unchanged);

/**
 * Fires when a sensor is missing from its engine's Batches for missingSeconds in a row. Call once
 * per expected sensor per Batch, with readings = [] when the sensor is absent. A sensor with only
 * corrupt readings is present. Opens at the first missing second.
 */
export const dropout: Rule = (config, given, readings, ctx) => {
  const { sensorType, spec, key } = setup("dropout", config, ctx);
  const rules = config.rules.dropout;
  const state = { ...given };
  if (state.lastSecond !== undefined && ctx.second <= state.lastSecond) return [state, []];
  state.lastSecond = ctx.second;
  if (readings.length > 0 || ctx.corrupt) {
    delete state.missingFrom;
    if (state.openedAt === undefined) return [state, []];
    const { openedAt } = state;
    delete state.openedAt;
    return [state, [{ event: "close", ...key, openedAt, closedAt: ctx.second * 1000, peakValue: null }]];
  }
  if (ctx.secondsInPhase < rules.graceSeconds) {
    delete state.missingFrom;
    return [state, []];
  }
  state.missingFrom ??= ctx.second;
  const missing = ctx.second - state.missingFrom + 1;
  if (state.openedAt !== undefined || missing < rules.missingSeconds) return [state, []];
  state.openedAt = state.missingFrom * 1000;
  const detail = `${sensorType} missing for ${missing} s in ${ctx.phase}`;
  return [state, [opened(key, spec.severity, ctx, state.openedAt, null, detail)]];
};

function outsideLimits({ ts, value }: Point, lim: Lim): Found {
  const { unit } = lim;
  if (value > lim.max) return [`${g(value)} ${unit} above max ${g(lim.max)} ${unit}`, ts];
  if (value < lim.min) return [`${g(value)} ${unit} below min ${g(lim.min)} ${unit}`, ts];
  return null;
}

function tooFast(reading: Point, lim: Lim, state: RuleState): Found {
  // A baseline from inside grace may be the ramp's last reading, a step noise can push past the
  // max: it only seeds the next rate, unless an Alert is already open.
  if (state.lastTs === undefined || (state.lastInGrace && state.openedAt === undefined)) return null;
  const rate = ((reading.value - state.lastValue!) * 1000) / (reading.ts - state.lastTs);
  if (Math.abs(rate) <= lim.maxRatePerSec) {
    // An open Alert stays open until the value is back inside [min, max].
    return state.openedAt !== undefined ? outsideLimits(reading, lim) : null;
  }
  const { unit } = lim;
  const moved = rate > 0 ? "rose" : "fell";
  return [`${moved} ${g(Math.abs(rate))} ${unit}/s, above max ${g(lim.maxRatePerSec)} ${unit}/s`, reading.ts];
}

function drifting({ ts, value }: Point, lim: Lim, state: RuleState): Found {
  const windowSeconds = lim.windowSeconds!;
  const second = Math.floor(ts / 1000);
  // Per-second [second, sum, count] buckets keep the state to windowSeconds entries.
  const window = (state.window ?? []).filter((b) => b[0] > second - windowSeconds);
  // Readings outside [min, max] are threshold's anomaly; a spike must not move the mean.
  if (lim.min <= value && value <= lim.max) {
    const [, total, count] = window.at(-1)?.[0] === second ? window.pop()! : [0, 0, 0];
    window.push([second, total + value, count + 1]);
  }
  state.window = window;
  if (window.length === 0) return null;
  const mean = pythonSum(window.map((b) => b[1])) / window.reduce((n, b) => n + b[2], 0);
  const off = Math.abs(mean - lim.nominal);
  const { unit, driftTolerance: tolerance } = lim;
  if (off <= tolerance) {
    delete state.runStart;
    return null;
  }
  const detail =
    `mean ${g(mean)} ${unit} over ${windowSeconds} s is ${g(off)} ${unit} from ` +
    `nominal ${g(lim.nominal)} ${unit}, above tolerance ${g(tolerance)} ${unit}`;
  return sustained(state, ts, ts, lim.sustainSeconds!, detail);
}

function unchanged({ ts, value }: Point, lim: Lim, state: RuleState): Found {
  if (state.lastValue !== value) {
    delete state.runStart;
    return null;
  }
  const seconds = lim.unchangedSeconds!;
  // The run starts at the previous reading: the first with this value.
  return sustained(state, ts, state.lastTs!, seconds, `unchanged at ${g(value)} ${lim.unit} over ${seconds} s`);
}

/** [detail, run start] once the run that began at `start` has lasted `seconds`. */
function sustained(state: RuleState, ts: number, start: number, seconds: number, detail: string): Found {
  state.runStart ??= start;
  return ts - state.runStart >= seconds * 1000 ? [detail, state.runStart] : null;
}

function setup(rule: RuleName, config: SensorsConfig, ctx: Context) {
  const sensorType = ctx.sensorId.slice(ctx.sensorId.indexOf(".") + 1);
  const key: AlertKey = { flightId: ctx.flightId, sensorId: ctx.sensorId, rule };
  return { sensorType, spec: config.sensorTypes[sensorType], key };
}

function opened(
  key: AlertKey,
  severity: Severity,
  ctx: Context,
  openedAt: number,
  peakValue: number | null,
  detail: string,
): AlertEvent {
  return { event: "open", ...key, severity, phase: ctx.phase, openedAt, peakValue, detail };
}

/**
 * One Alert per anomaly: open when `offence` first returns [detail, openedAt], track the peak, and
 * close once it has returned null for the Rule's normalSeconds, if it has any.
 */
function evaluate(
  rule: Exclude<RuleName, "dropout">,
  config: SensorsConfig,
  given: RuleState,
  readings: Point[],
  ctx: Context,
  offence: (reading: Point, lim: Lim, state: RuleState) => Found,
): [RuleState, AlertEvent[]] {
  const { sensorType, spec, key } = setup(rule, config, ctx);
  const rules = config.rules[rule];
  const lim: Lim = { ...spec.phases[ctx.phase], ...rules, unit: spec.unit };
  const inGrace = ctx.secondsInPhase < rules.graceSeconds;
  const phaseStart = (ctx.second - ctx.secondsInPhase) * 1000;
  // A reading stands for the interval up to the next one: 10 readings at 10 Hz last 1 s.
  const wait = (lim.normalSeconds ?? 0) * 1000 - Math.ceil(1000 / config.rateHz);
  const state = { ...given };
  const events: AlertEvent[] = [];
  let reportedPeak = state.peakValue;
  const close = (closedAt: number) => {
    const { openedAt, peakValue } = state as Required<RuleState>;
    events.push({ event: "close", ...key, openedAt, closedAt, peakValue });
    delete state.openedAt;
    delete state.peakValue;
    delete state.nominal;
    delete state.normalRun;
  };
  for (const { ts, value } of [...readings].sort((a, b) => a.ts - b.ts)) {
    if (state.lastTs !== undefined && ts <= state.lastTs) continue;
    let normalFrom = state.normalRun?.[1] === state.lastTs ? state.normalRun?.[0] : undefined;
    if (normalFrom !== undefined && normalFrom < phaseStart) {
      // The new Phase has other limits, and its ramp starts outside them.
      close(normalFrom);
      normalFrom = undefined;
    }
    const found = offence({ ts, value }, lim, state);
    // A sustained run starts after grace, so openedAt never falls inside it.
    if (inGrace) delete state.runStart;
    Object.assign(state, { lastTs: ts, lastValue: value, lastInGrace: inGrace });
    if (state.openedAt !== undefined) {
      const { peakValue, nominal } = state as Required<RuleState>;
      if (found === null) {
        normalFrom ??= ts;
        if (ts - normalFrom >= wait) close(normalFrom);
        else state.normalRun = [normalFrom, ts];
      } else if (Math.abs(value - nominal) > Math.abs(peakValue - nominal)) {
        // Against the opening Phase's nominal: the Alert may outlive its Phase.
        state.peakValue = value;
      }
    } else if (found !== null && !inGrace) {
      const [detail, openedAt] = found;
      Object.assign(state, { openedAt, peakValue: value, nominal: lim.nominal });
      reportedPeak = value;
      events.push(opened(key, spec.severity, ctx, openedAt, value, `${sensorType} ${detail} for ${ctx.phase}`));
    }
  }
  if (state.openedAt !== undefined && state.peakValue !== reportedPeak) {
    events.push({ event: "peak", ...key, openedAt: state.openedAt, peakValue: state.peakValue! });
  }
  return [state, events];
}

/**
 * Python's format(x, "g"), which the Python details use: 6 significant digits, trailing zeros
 * dropped, an exponent below 1e-4 or from 1e6. CPython rounds the exact binary value, so an exact
 * tie goes to the even digit where toPrecision would round it up. toExponential(99) gives those
 * exact digits for any double between ~1e-20 and ~1e100 (at most 100 significant digits).
 */
function g(x: number): string {
  if (x === 0) return Object.is(x, -0) ? "-0" : "0";
  const [mantissa, e] = Math.abs(x).toExponential(99).split("e");
  const digits = mantissa.replace(".", "");
  let kept = Number(digits.slice(0, 6));
  const rest = digits.slice(6);
  if (rest[0] > "5" || (rest[0] === "5" && (/[1-9]/.test(rest.slice(1)) || kept % 2 === 1))) kept++;
  let exp = Number(e);
  if (kept === 1_000_000) {
    kept = 100_000;
    exp++;
  }
  const sign = x < 0 ? "-" : "";
  const sig = String(kept);
  if (exp < -4 || exp >= 6) {
    const power = `${exp < 0 ? "-" : "+"}${String(Math.abs(exp)).padStart(2, "0")}`;
    return `${sign}${trimZeros(`${sig[0]}.${sig.slice(1)}`)}e${power}`;
  }
  const fixed = exp >= 0 ? `${sig.slice(0, exp + 1)}.${sig.slice(exp + 1)}` : `0.${"0".repeat(-exp - 1)}${sig}`;
  return sign + trimZeros(fixed);
}

const trimZeros = (decimal: string) => decimal.replace(/0+$/, "").replace(/\.$/, "");

/**
 * Python's built-in sum() of floats, which since 3.12 adds with Neumaier compensation (CPython's
 * builtin_sum_impl). A plain running sum differs in the last bits about a third of the time, and
 * would move drift's mean differently from the processor's.
 */
function pythonSum(values: number[]): number {
  let sum = 0;
  let c = 0;
  for (const x of values) {
    const t = sum + x;
    c += Math.abs(sum) >= Math.abs(x) ? sum - t + x : x - t + sum;
    sum = t;
  }
  return c && Number.isFinite(c) ? sum + c : sum;
}
