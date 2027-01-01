import { describe, expect, it } from "vitest";
import { sensors } from "../src/config";
import { parseLink } from "../src/link";
import { advance, ASCENT, AUTOMATIC_FAULTS, FAULT_BUTTONS, inject, LINK_FAULT_START, startLive, type FaultButton } from "../src/live";
import { START } from "./flights";

describe("parseLink", () => {
  it.each(FAULT_BUTTONS)("reads fault=%s", (fault) => {
    expect(parseLink(`?fault=${fault}`)).toEqual({ fault, speed: undefined });
  });

  it("reads both speeds, alone or with a Fault, in any order and beside other parameters", () => {
    expect(parseLink("?speed=1")).toEqual({ fault: undefined, speed: 1 });
    expect(parseLink("?speed=4&utm=x&fault=drift")).toEqual({ fault: "drift", speed: 4 });
  });

  it.each([
    "",
    "?",
    "?fault",
    "?fault=",
    "?fault=corrupt",
    "?fault=Spike",
    "?fault=spike+",
    "?fault=spike%20",
    "?fault=spike%00",
    "?fault=spike%0A",
    "?fault=%73pike%2",
    "?fault=%FF%FE",
    "?fault=%",
    "?fault=toString",
    "?fault=__proto__",
    "?fault=spike,drift",
    "?fault[]=spike",
    "?Fault=spike",
    "?fault=<img src=x onerror=alert(1)>",
    "?fault=%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E",
    "?fault=spike&fault=spike",
    "?fault=spike&fault=drift",
    "?fault=spike&fault=",
    "?fault=spike&%66ault=drift",
    "?speed=2",
    "?speed=04",
    "?speed=4.0",
    "?speed=4x",
    "?speed=-4",
    "?speed=1e0",
    "?speed=Infinity",
    "?speed=1&speed=4",
  ])("ignores %j", (search) => {
    expect(parseLink(search)).toEqual({ fault: undefined, speed: undefined });
  });

  it("keeps the good parameter when the other is bad", () => {
    expect(parseLink("?fault=nope&speed=4")).toEqual({ fault: undefined, speed: 4 });
    expect(parseLink("?fault=stuck&speed=4&speed=4")).toEqual({ fault: "stuck", speed: undefined });
  });
});

describe("a Fault from a link", () => {
  /** [rule, sensor, seconds from the Fault's start to openedAt] for each Alert it adds to a Flight. */
  const added = (button: FaultButton, startSecond: number) => {
    const plain = startLive(START, "seed-1");
    advance(plain, 1_000_000);
    const live = startLive(START, "seed-1");
    if (startSecond === LINK_FAULT_START) inject(live, button, startSecond);
    else {
      advance(live, (startSecond - 1 - ASCENT) * 1000);
      expect(inject(live, button).startSecond).toBe(startSecond);
    }
    advance(live, 1_000_000);
    const automatic = new Set(plain.alerts.map((a) => a.alertKey));
    // Both automatic Faults still raise their own Alerts, neither merged with this one.
    expect(live.alerts.filter((a) => automatic.has(a.alertKey))).toHaveLength(3);
    return live.alerts
      .filter((a) => !automatic.has(a.alertKey))
      .map((a) => [a.rule, a.sensorId, Math.round(a.openedAt / 1000 - START - startSecond)]);
  };

  it.each(FAULT_BUTTONS)("%s early in ascent raises the same Alerts, as soon, as one long after every Rule's grace", (button) => {
    const late = 100;
    // silence has no grace, and the Demo does not run it.
    expect(late - ASCENT).toBeGreaterThan(Math.max(...Object.values(sensors.rules).map((r) => r.graceSeconds ?? 0)));
    const alerts = added(button, LINK_FAULT_START);
    expect(alerts.length).toBeGreaterThan(0);
    expect(alerts).toEqual(added(button, late));
  });

  it("starts before the last automatic Fault", () => {
    expect(LINK_FAULT_START).toBeLessThan(ASCENT + AUTOMATIC_FAULTS.at(-1)!.after);
  });
});
