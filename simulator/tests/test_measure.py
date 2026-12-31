"""scripts/measure.py without a cluster: what chaos expects, from made-up k6 output and alerts."""

import gzip
import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2] / "scripts"))
import measure


def check(engine, second, ok=1, spike="false"):
    metadata = {"engineId": engine, "second": str(second), "spike": spike}
    return {
        "type": "Point",
        "metric": "checks",
        "data": {"value": ok, "metadata": metadata},
    }


def test_chaos_leaves_out_only_the_silence_that_begins_when_the_load_ends(tmp_path):
    points = [
        *(check("engine-1001", second) for second in range(100, 160)),
        *(check("engine-1002", second) for second in range(100, 159)),
        check("engine-1002", 159, ok=0),
    ]
    with gzip.open(tmp_path / "run-k6.json.gz", "wt") as f:
        f.writelines(json.dumps(point) + "\n" for point in points)

    want = measure.expected(tmp_path / "run")

    assert want["lastSeconds"] == {"engine-1001": 159, "engine-1002": 158}
    stored = [
        ["engine-1001", "silence", 160],
        ["engine-1002", "silence", 126],  # in mid-load
        ["engine-1002", "silence", 159],
        ["engine-1002.chamber_temp", "threshold", 159],
    ]
    assert measure.under_load(stored, want["lastSeconds"]) == [
        ["engine-1002", "silence"],
        ["engine-1002.chamber_temp", "threshold"],
    ]
