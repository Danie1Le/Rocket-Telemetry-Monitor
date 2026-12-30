"""scripts/e2e.py without a cluster: kubectl, GET /alerts and the clock are stand-ins."""

import json
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[2] / "scripts"))
import e2e

START = 1_794_233_040
FLIGHT = datetime.fromtimestamp(START, UTC).strftime("%Y%m%dT%H%M%SZ")
FAULT_START = START + 60  # every scenario's first fault
DEPLOYMENT = {
    "spec": {
        "template": {
            "metadata": {"labels": {"app": "simulator"}},
            "spec": {
                "containers": [
                    {
                        "name": "simulator",
                        "image": "telemetry/simulator:local",
                        "env": [{"name": "INGEST_URL", "value": "http://ingest"}],
                    }
                ],
                "volumes": [{"name": "sensors"}],
            },
        }
    }
}


def alert(sensor, rule, after=1):
    opened = (FAULT_START + after) * 1000
    return {"sensorId": sensor, "rule": rule, "openedAt": opened}


class Cluster:
    """Answers the kubectl calls e2e.py makes. A pod's flight id ends in its engine number,
    and GET /alerts returns what `raised` holds for that flight."""

    def __init__(self):
        self.calls, self.pods, self.deleted, self.raised = [], {}, [], {}
        self.unready = None  # a scenario whose pod never gets ready
        self.restarts = 0

    def kubectl(self, *args, **kwargs):
        self.calls.append(args)
        if args[:2] == ("get", "deployment/simulator"):
            return json.dumps(DEPLOYMENT)
        if args[0] == "create":
            pod = json.loads(kwargs["input"])
            self.pods[pod["metadata"]["name"]] = pod
        if args[0] == "wait" and self.unready and self.unready in args[1]:
            raise subprocess.CalledProcessError(
                1, "kubectl", stderr="timed out waiting for the condition"
            )
        if args[0] == "get" and "restartCount" in args[-1]:
            return str(self.restarts)
        if args[:2] == ("get", "pods"):
            return "pod/simulator-old\npod/simulator-new\n"
        if args[0] == "logs":
            if "simulator-new" in args[1]:
                return f"flight {FLIGHT}-0001 started"
            pod = self.pods[args[1].removeprefix("pod/")]
            return f"flight {FLIGHT}-{self.env(pod)['ENGINE_OFFSET']} started"
        if args[0] == "delete":
            self.deleted += self.pods
            self.pods = {}
        return ""

    def alerts(self, flight_id):
        return self.raised.get(flight_id.removeprefix(f"{FLIGHT}-"), [])

    @staticmethod
    def env(pod):
        env = pod["spec"]["containers"][0]["env"]
        return {e["name"]: e["value"] for e in env}


@pytest.fixture
def cluster(monkeypatch):
    fake, now = Cluster(), threading.local()

    def clock():
        return getattr(now, "t", START)

    def sleep(seconds):
        now.t = clock() + seconds

    monkeypatch.setattr(e2e, "kubectl", fake.kubectl)
    monkeypatch.setattr(e2e, "alerts", fake.alerts)
    monkeypatch.setattr(e2e, "time", SimpleNamespace(time=clock, sleep=sleep))
    return fake


def test_a_scenario_with_an_engine_flies_in_its_own_pod(cluster):
    cluster.raised["2"] = [alert("engine-3.tank_pressure", "dropout")]
    rows = e2e.run_scenario("dropout", engine=3)
    assert [r[:3] for r in rows] == [("dropout", "engine-3.tank_pressure", "dropout")]
    (pod,) = cluster.pods.values()
    assert pod["metadata"]["labels"]["app"] == "simulator"  # its NetworkPolicy applies
    assert pod["spec"]["volumes"] == [{"name": "sensors"}]
    assert pod["spec"]["containers"][0]["image"] == "telemetry/simulator:local"
    assert cluster.env(pod) == {
        "INGEST_URL": "http://ingest",
        "SCENARIO": "/etc/telemetry/scenarios/dropout.yaml",
        "ENGINE_OFFSET": "2",
    }
    assert not any(call[0] == "patch" for call in cluster.calls)
    # Past the 5 min ready wait, 1 min log wait and longest watch (a 180 s flight plus 30 s).
    assert pod["spec"]["activeDeadlineSeconds"] > 300 + 60 + 210


def test_a_scenario_without_an_engine_restarts_the_deployment(cluster):
    # What measure.py's detection command times.
    cluster.raised["0001"] = [alert("engine-1.tank_pressure", "dropout")]
    rows = e2e.run_scenario("dropout")
    assert [r[:3] for r in rows] == [("dropout", "engine-1.tank_pressure", "dropout")]
    assert [c[:2] for c in cluster.calls] == [
        ("patch", "deployment/simulator"),
        ("rollout", "status"),
        ("get", "pods"),
        ("logs", "pod/simulator-new"),
    ]


@pytest.mark.parametrize(
    "raised",
    [
        [],
        [alert("engine-1.tank_pressure", "dropout")],  # another flight's engine
        [
            alert("engine-3.tank_pressure", "dropout"),
            alert("engine-3.vibration", "drift"),
        ],
    ],
    ids=["missing", "wrong engine", "one too many"],
)
def test_any_other_alerts_fail_the_scenario(cluster, raised):
    cluster.raised["2"] = raised
    with pytest.raises(AssertionError, match="dropout: alerts"):
        e2e.run_scenario("dropout", engine=3)


def test_an_alert_that_appears_after_the_bound_fails(cluster, monkeypatch):
    late = alert("engine-3.tank_pressure", "dropout")
    monkeypatch.setattr(
        e2e,
        "alerts",
        lambda _: [late] if e2e.time.time() > FAULT_START + e2e.BOUND else [],
    )
    with pytest.raises(AssertionError, match="later than 30 s"):
        e2e.run_scenario("dropout", engine=3)


def answer_until(monkeypatch, end):
    """GET /alerts answers "no alerts" before `end` seconds of flight, then is unreachable."""

    def alerts(_):
        if e2e.time.time() - START < end:
            return []
        raise ConnectionRefusedError

    monkeypatch.setattr(e2e, "alerts", alerts)


# corrupt's last fault ends at second 150; none is watched to the end of its flight, 180.
@pytest.mark.parametrize(("scenario", "last"), [("corrupt", 150), ("none", 180)])
def test_silence_passes_only_if_alerts_answered_after_the_last_fault(
    cluster, monkeypatch, scenario, last
):
    answer_until(monkeypatch, last + 1)
    assert e2e.run_scenario(scenario, engine=3) == []
    answer_until(monkeypatch, last)
    with pytest.raises(AssertionError, match=f"{scenario}: GET /alerts never answered"):
        e2e.run_scenario(scenario, engine=3)


def test_a_flight_whose_simulator_restarted_fails(cluster):
    cluster.restarts = 1
    with pytest.raises(AssertionError, match="none: its simulator restarted 1 time"):
        e2e.run_scenario("none", engine=3)


def run_main(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["e2e.py", *args])
    return e2e.main()


def raise_expected(cluster, *scenarios):
    for engine, scenario in enumerate(scenarios, start=2):
        cluster.raised[str(engine - 1)] = [
            alert(sensor.replace("engine-1", f"engine-{engine}"), rule)
            for sensor, rule in e2e.EXPECTED[scenario]
        ]


def test_every_scenario_flies_at_once_on_its_own_engine(cluster, monkeypatch, capsys):
    raise_expected(cluster, *e2e.EXPECTED)
    together = threading.Barrier(len(e2e.EXPECTED), timeout=10)
    start = e2e.start_pod
    monkeypatch.setattr(e2e, "start_pod", lambda *a: together.wait() and 0 or start(*a))
    assert run_main(monkeypatch) == 0
    out = capsys.readouterr().out
    for scenario in ("spike", "dropout", "stuck", "drift", "corrupt", "none"):
        assert f"PASS {scenario}: {len(e2e.EXPECTED[scenario])} alert(s)" in out
    assert len(cluster.deleted) == 6
    assert cluster.pods == {}


def test_a_failure_is_named_with_its_log_and_the_others_report(
    cluster, monkeypatch, capsys
):
    raise_expected(cluster, *e2e.EXPECTED)
    cluster.raised["2"] = []  # dropout, the second scenario
    cluster.unready = "stuck"
    assert run_main(monkeypatch) == 1
    out = capsys.readouterr().out
    assert "FAIL dropout: AssertionError: dropout: alerts []" in out
    assert f"dropout: | flight {FLIGHT}-2 started" in out
    assert "FAIL stuck: CalledProcessError" in out
    assert "stuck: | timed out waiting for the condition" in out
    for scenario in ("spike", "drift", "corrupt", "none"):
        assert f"PASS {scenario}" in out
    assert "engine-5.vibration" in out  # the table keeps the rows that passed
    assert cluster.pods == {}


def test_named_scenarios_fly_alone_and_may_repeat(cluster, monkeypatch, capsys):
    raise_expected(cluster, "spike", "spike")
    assert run_main(monkeypatch, "spike", "spike") == 0
    assert capsys.readouterr().out.count("PASS spike: 2 alert(s)") == 2
    assert sorted(cluster.deleted) == ["simulator-e2e-2-spike", "simulator-e2e-3-spike"]


def test_pods_left_by_a_killed_run_are_removed_first(cluster, monkeypatch):
    raise_expected(cluster, "spike")
    cluster.pods["simulator-e2e-2-spike"] = {}
    assert run_main(monkeypatch, "spike") == 0
    verbs = [call[0] for call in cluster.calls]
    assert verbs.index("delete") < verbs.index("create")
