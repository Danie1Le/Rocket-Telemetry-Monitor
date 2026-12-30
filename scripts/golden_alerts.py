"""Writes the golden Alert events that hold the Demo's TypeScript Rules to the processor's
(docs/adr/0002-demo-runs-a-typescript-port-of-the-rules.md).

For each scenario, the real simulator makes one Flight's Batches with a fixed seed, and the
processor's real `alerts.record` runs them in order. Only Valkey and the DynamoDB write are
replaced, by in-memory stand-ins, so phase starts, rule state, pending events and the Rules
themselves are the processor's own code. One more Flight, `hover`, has a sensor crossing its
limit back and forth, which no scenario does. Writes <out>/<scenario>.json with each Batch as the
processor sees it (ingest's view: valid readings, plus rejectedCounts) and every Alert event
(open, peak, close) in order.

Real: the simulator, `alerts.record`, `alerts.detect`, the Rules, phase starts and rule state.
Re-implemented or stubbed: Valkey, the DynamoDB `_write`, the ingest validation (`ingest()`) and the
SQS message shape (`message()`). So ingest checks and DynamoDB's conditional peak/close writes are
out of the golden's scope; in-order, single-writer replay makes them equivalent today.

Run with `npm run golden` in demo/.
"""

import json
import random
import sys
from functools import partial
from pathlib import Path

from processor import alerts
from processor.contracts import load_sensors
from simulator.faults import apply_faults, load_scenario
from simulator.flight import check_config, flight_seconds, make_batch, start_flight

SCENARIOS = Path(__file__).resolve().parents[1] / "scenarios"
START = 1_796_025_304  # 2026-11-30T07:55:04Z, the Demo tests' Flight start
SEED = 1
# When chamber_temp hovers at its max in the `hover` golden, in seconds from the Flight's start:
# mid-ascent, then until half a second before ascent ends and before the Flight does, so an Alert
# is waiting to close at each.
HOVERS = [(60, 70), (155, 159.5), (175, 179.5)]


class Valkey:
    """The calls alerts._update makes, in memory. One process, so a transaction never conflicts."""

    def __init__(self):
        self.data = {}

    def transaction(self, apply, *keys, **kwargs):
        return apply(self)

    def mget(self, keys):
        return [self.data.get(key) for key in keys]

    def multi(self):
        pass

    def set(self, key, value, ex):
        self.data[key] = value


def ingest(cfg: dict, batch: dict) -> tuple[dict, dict]:
    """The Batch with only valid readings, and per-sensor counts of the corrupt ones.

    Ingest's per-reading checks (contracts/http-batch.schema.json#/$defs/reading) except its
    clock skew: the simulator's corrupt_stale and corrupt_future shift ts out of the Batch
    second too, so the result is the same.
    """
    valid, rejected = [], {}
    for r in batch["readings"]:
        unit = cfg["sensorTypes"][r["sensorId"].split(".", 1)[1]]["unit"]
        in_second = batch["second"] * 1000 <= r["ts"] <= batch["second"] * 1000 + 999
        if "value" in r and r["unit"] == unit and in_second:
            valid.append(r)
        else:
            rejected[r["sensorId"]] = rejected.get(r["sensorId"], 0) + 1
    return {**batch, "readings": valid}, rejected


def message(batch: dict, rejected: dict) -> dict:
    """The fields of the SQS message (contracts/sqs-message.schema.json) that detect reads."""
    readings = {}
    for r in batch["readings"]:
        readings.setdefault(r["sensorId"], []).append(
            {"ts": r["ts"], "value": r["value"]}
        )
    return {**batch, "readings": readings, "rejectedCounts": rejected}


def hover(cfg: dict, batch: dict, rng: random.Random) -> dict:
    """The Batch with chamber_temp moved to within 2x noise of its max during HOVERS."""
    lim = cfg["sensorTypes"]["chamber_temp"]["phases"][batch["phase"]]
    for r in batch["readings"]:
        at = r["ts"] / 1000 - START
        if r["sensorId"].endswith(".chamber_temp") and any(
            start <= at < end for start, end in HOVERS
        ):
            r["value"] = lim["max"] + rng.uniform(-2, 2) * lim["noise"]
    return batch


def fly(cfg: dict, faults: list[dict], change=lambda batch: batch) -> dict:
    """One seeded Flight with `faults`, each Batch then put through `change`, through the
    processor in second order: its golden."""
    flight = start_flight(START, random.Random(SEED))
    valkey, events, batches = Valkey(), [], []
    alerts._valkey = lambda: valkey
    # _write turns an event into alert fields, dropping `event` and the peak's `nominal`, which
    # only DynamoDB's conditional write needs. Keep `event` to tell opens, peaks and closes apart.
    alerts._write = lambda e: events.append(
        {k: v for k, v in e.items() if k != "nominal"}
    )
    for second in range(START, START + flight_seconds(cfg)):
        for engine in range(1, cfg["engineCount"] + 1):
            made = change(make_batch(cfg, flight, engine, second))
            batch, rejected = ingest(cfg, apply_faults(cfg, faults, flight, made))
            alerts.record(message(batch, rejected))
            batches.append({"batch": batch, "rejectedCounts": rejected})
    return {"batches": batches, "events": events}


def main() -> None:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    cfg = load_sensors()
    check_config(cfg)
    goldens = {
        path.stem: fly(cfg, load_scenario(path, cfg))
        for path in sorted(SCENARIOS.glob("*.yaml"))
    }
    goldens["hover"] = fly(cfg, [], partial(hover, cfg, rng=random.Random(SEED)))
    for name, golden in goldens.items():
        (out / f"{name}.json").write_text(json.dumps(golden))
        print(f"{name}: {len(golden['events'])} Alert events")


if __name__ == "__main__":
    main()
