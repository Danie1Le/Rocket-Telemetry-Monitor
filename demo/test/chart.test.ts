import { describe, expect, it } from "vitest";
import { steps, stripPath, yRange } from "../src/chart";

const view = { from: 1_000, span: 1_000, lo: 0, hi: 10, w: 100, h: 50 };

describe("stripPath", () => {
  it("maps time to x and value to y, bottom-up", () => {
    expect(stripPath([{ ts: 1_000, value: 0 }, { ts: 1_500, value: 10 }, { ts: 2_000, value: 5 }], view, 500)).toBe(
      "M0 50L50 0L100 25",
    );
  });

  it("breaks the line where Readings are missing for longer than the gap", () => {
    expect(stripPath([{ ts: 1_000, value: 0 }, { ts: 1_100, value: 0 }, { ts: 1_500, value: 0 }], view, 150)).toBe(
      "M0 50L10 50M50 50",
    );
  });

  it("is empty with no Readings", () => {
    expect(stripPath([], view, 150)).toBe("");
  });
});

describe("steps", () => {
  it("holds each sampled value until the next sample", () => {
    const sampled = [
      { ts: 0, value: 1 },
      { ts: 10, value: 5 },
      { ts: 20, value: 2 },
    ];
    const run = { from: 0, span: 20, lo: 0, hi: 10, w: 100, h: 50 };
    expect(stripPath(steps(sampled), run, Infinity)).toBe("M0 45L50 45L50 25L100 25L100 40");
  });

  it("is empty with no samples", () => {
    expect(steps([])).toEqual([]);
  });
});

describe("yRange", () => {
  const lim = { min: 3_100, max: 3_600 };

  it("shows the Phase's limits with a margin when every value is inside them", () => {
    expect(yRange([3_300, 3_350], lim)).toEqual([3_000, 3_700]);
  });

  it("stretches to a value outside the limits, such as a spike", () => {
    expect(yRange([3_300, 4_700], lim)).toEqual([3_000, 4_800]);
  });
});
