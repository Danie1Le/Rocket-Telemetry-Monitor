"""Runs fault scenarios end to end (kind by default, any cluster with --context).

The default cluster is the kind cluster from scripts/kind-up.sh.

The scenarios fly at the same time, each in its own simulator pod on its own engine. For each:
start the pod, read the flight's id from its log, poll GET /alerts through the Gateway, and
assert the flight raises exactly the expected alerts. The pods are deleted at the end; the
simulator Deployment keeps flying engine-1 throughout.
Prints each alert's detection time in seconds after its fault starts: `opened` is the alert's
openedAt, `appeared` is when GET /alerts first returned it (polled every second, on this
machine's clock: on Docker Desktop that can run a second or two behind the cluster's).

On kind, GET /alerts goes to localhost:8080, which k8s/kind.yaml maps to the Gateway's
NodePort. Any other context has no such mapping, so the script runs `kubectl port-forward` to
the Gateway's Envoy Service (see gateway()) and polls through that. Through a port-forward,
`appeared` also includes the tunnel's latency through the API server (tens to hundreds of ms,
well under the 1 s poll).

Run from the repo root: uv run --project simulator scripts/e2e.py [--context C] [scenario ...]
"""

import argparse
import atexit
import base64
import json
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

from simulator.contracts import load_sensors
from simulator.faults import load_scenario
from simulator.flight import flight_seconds

KIND_CONTEXT = "kind-telemetry"
NAMESPACE = "telemetry"
# Every kubectl call reads this; main() here and in measure.py set it from --context.
CONTEXT = KIND_CONTEXT
ALERTS_URL = "http://localhost:8080/alerts?flightId="
# Envoy Gateway labels the Envoy Service it creates for a Gateway with the Gateway's name and
# namespace. The Service's own name ends in a hash, so it is looked up, not hardcoded.
GATEWAY_LABELS = (
    "gateway.envoyproxy.io/owning-gateway-name=telemetry,"
    f"gateway.envoyproxy.io/owning-gateway-namespace={NAMESPACE}"
)
# Seconds gateway() waits for the Envoy Service to have a ready endpoint, e.g. right after
# the cluster comes up or while Envoy rolls, before it fails.
GATEWAY_WAIT_SECONDS = 60
GATEWAY_POLL_SECONDS = 5
SCENARIOS = Path(__file__).resolve().parents[1] / "scenarios"
# Seconds from a fault's start until its alert must be readable, and how long after the last
# fault ends a late alert is still awaited. The rules alone take up to 13 s (drift: rolling
# window plus sustain); the rest covers simulator -> ingest -> SQS -> processor -> DynamoDB.
BOUND = 30
# Seconds a start_pod() pod may live: a safety net if this script dies before deleting it.
# Past the 5 min wait for Ready, 1 min for its log and the longest watch (3.5 min).
POD_SECONDS = 900
# main()'s first engine: the simulator Deployment flies engine-1.
FIRST_ENGINE = 2
# (sensorId, rule) of every alert a scenario's flight raises, and nothing else. Scenarios
# fault engine-1; a flight on another engine raises the same alerts there.
EXPECTED = {
    "spike": [
        ("engine-1.chamber_temp", "rate_of_change"),
        ("engine-1.chamber_temp", "threshold"),
    ],
    "dropout": [("engine-1.tank_pressure", "dropout")],
    "stuck": [("engine-1.fuel_flow", "flatline")],
    "drift": [("engine-1.vibration", "drift")],
    "corrupt": [],
    "none": [],
}


def use_context(name: str) -> None:
    global CONTEXT
    CONTEXT = name
    gateway.cache_clear()
    api_key.cache_clear()


def add_context_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--context",
        default=KIND_CONTEXT,
        help=f"kube context of the cluster to run against (default {KIND_CONTEXT})",
    )


def kubectl_argv(*args: str, namespace: str | None = NAMESPACE) -> list[str]:
    """kubectl on CONTEXT. namespace=None leaves -n out (for -A, or a cluster-wide read)."""
    return [
        "kubectl",
        "--context",
        CONTEXT,
        *(["-n", namespace] if namespace else []),
        *args,
    ]


def kubectl(*args: str, namespace: str | None = NAMESPACE, **kwargs) -> str:
    """Runs kubectl_argv(); kwargs go to subprocess.run (input=, cwd=)."""
    return subprocess.run(
        kubectl_argv(*args, namespace=namespace),
        check=True,
        capture_output=True,
        text=True,
        **kwargs,
    ).stdout


def ready_gateway() -> dict | None:
    """The Gateway's Envoy Service if one has a ready endpoint, else None."""
    found = kubectl(
        "get", "services", "-A", "-l", GATEWAY_LABELS, "-o", "json", namespace=None
    )
    for service in json.loads(found)["items"]:
        namespace, name = service["metadata"]["namespace"], service["metadata"]["name"]
        selector = f"kubernetes.io/service-name={name}"
        slices = kubectl(
            "get", "endpointslices", "-l", selector, "-o", "json", namespace=namespace
        )
        endpoints = [
            e for s in json.loads(slices)["items"] for e in s.get("endpoints") or []
        ]
        if any(e.get("conditions", {}).get("ready") for e in endpoints):
            port = service["spec"]["ports"][0]["port"]
            return {"namespace": namespace, "service": name, "port": port}
    return None


@cache
def gateway() -> dict:
    """The Gateway's Envoy Service (namespace, service, port), waiting up to
    GATEWAY_WAIT_SECONDS for a ready endpoint. There is no fallback to ingest's own Service:
    a run that skipped the Gateway would measure a different path."""
    deadline = time.time() + GATEWAY_WAIT_SECONDS
    while (target := ready_gateway()) is None:
        if time.time() > deadline:
            raise SystemExit(
                f"no ready Envoy Service for Gateway telemetry after "
                f"{GATEWAY_WAIT_SECONDS}s (labels {GATEWAY_LABELS}): is Envoy Gateway "
                "installed and the Gateway Programmed?"
            )
        print("waiting for a ready Envoy Service for Gateway telemetry", flush=True)
        time.sleep(GATEWAY_POLL_SECONDS)
    return target


def drain(stream) -> None:
    for _ in stream:
        pass


# Held while calling alerts_url(): concurrent scenarios share one port-forward.
forward_lock = threading.Lock()
forward: subprocess.Popen | None = None
forward_url = ""


def alerts_url() -> str:
    """GET /alerts?flightId= on kind's host port, or through a port-forward on any other
    context (restarted if it died, e.g. when the Envoy pod it was bound to restarted)."""
    global forward, forward_url
    if CONTEXT == KIND_CONTEXT:
        return ALERTS_URL
    if forward is None or forward.poll() is not None:
        target = gateway()
        # No local port (":80"): kubectl picks a free one and prints it.
        forward = subprocess.Popen(
            kubectl_argv(
                "port-forward",
                f"svc/{target['service']}",
                f":{target['port']}",
                namespace=target["namespace"],
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        atexit.register(forward.terminate)
        # "Forwarding from 127.0.0.1:54321 -> 10080", then the same for [::1].
        port, output = None, []
        for line in forward.stdout:
            if port := re.search(r"127\.0\.0\.1:(\d+)", line):
                break
            output.append(line.strip())
        if not port:  # kubectl exited without forwarding: say why
            raise SystemExit(
                f"kubectl port-forward to {target['service']} failed: "
                + (" | ".join(line for line in output if line) or "no output")
            )
        # It prints a line per connection: keep reading so the pipe never fills and blocks it.
        threading.Thread(target=drain, args=(forward.stdout,), daemon=True).start()
        forward_url = f"http://127.0.0.1:{port[1]}/alerts?flightId="
    return forward_url


def alerts_via() -> str:
    """How GET /alerts is reached, for the results JSON."""
    if CONTEXT == KIND_CONTEXT:
        return "kind host port 8080 -> Gateway NodePort"
    target = gateway()
    return f"kubectl port-forward -> svc/{target['service']} -n {target['namespace']}"


@cache
def api_key() -> str:
    """Ingest's X-Api-Key, from the Secret that scripts/ingest-key.sh creates."""
    key = kubectl("get", "secret/ingest-api-key", "-o", "jsonpath={.data.key}")
    return base64.b64decode(key).decode()


def scenario_env(scenario: str) -> dict:
    path = f"/etc/telemetry/scenarios/{scenario}.yaml"
    return {"name": "SCENARIO", "value": path}


def flight_of(pod: str) -> str:
    """The id of the flight a new simulator pod starts, from its log."""
    for _ in range(60):
        if found := re.search(r"flight (\S+) started", kubectl("logs", pod)):
            return found[1]
        time.sleep(1)
    raise AssertionError(f"{pod} started no flight within 60 s")


def start_flight(scenario: str) -> str:
    """Restarts the simulator on a scenario and returns the id of the flight it starts."""
    # restartedAt forces a new pod even when SCENARIO is unchanged (a repeated scenario).
    restarted = datetime.now(UTC).isoformat()
    template = {
        "metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": restarted}},
        "spec": {
            "containers": [{"name": "simulator", "env": [scenario_env(scenario)]}]
        },
    }
    patch = json.dumps({"spec": {"template": template}})
    kubectl("patch", "deployment/simulator", "-p", patch)
    kubectl("rollout", "status", "deployment/simulator", "--timeout=5m")
    # The old pod may still be terminating, and starting flights: read only the newest pod.
    newest = "--sort-by=.metadata.creationTimestamp"
    pods = kubectl("get", "pods", "-l", "app=simulator", "-o", "name", newest)
    return flight_of(pods.split()[-1])


def pod_name(scenario: str, engine: int) -> str:
    return f"simulator-e2e-{engine}-{scenario}"


def start_pod(scenario: str, engine: int) -> str:
    """Flies a scenario on one engine in a new pod, made from the simulator Deployment's pod
    template, and returns the id of the flight it starts."""
    deployment = json.loads(kubectl("get", "deployment/simulator", "-o", "json"))
    template = deployment["spec"]["template"]
    template["spec"]["containers"][0]["env"] += [
        scenario_env(scenario),
        {"name": "ENGINE_OFFSET", "value": str(engine - 1)},
    ]
    name = pod_name(scenario, engine)
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "labels": template["metadata"]["labels"] | {"e2e": "scenario"},
        },
        "spec": template["spec"] | {"activeDeadlineSeconds": POD_SECONDS},
    }
    kubectl("create", "-f", "-", input=json.dumps(pod))
    kubectl("wait", f"pod/{name}", "--for=condition=Ready", "--timeout=5m")
    return flight_of(f"pod/{name}")


def delete_pods() -> None:
    """Deletes every start_pod() pod. The simulator ignores SIGTERM and has nothing to finish."""
    kubectl("delete", "pods", "-l", "e2e=scenario", "--grace-period=1")


def alerts(flight_id: str) -> list[dict]:
    with forward_lock:
        url = alerts_url()
    request = urllib.request.Request(url + flight_id, headers={"X-Api-Key": api_key()})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def run_scenario(scenario: str, engine: int | None = None) -> list[tuple]:
    """Flies one scenario; returns (scenario, sensorId, rule, opened, appeared) per alert.

    It restarts the simulator Deployment on the scenario, or, given an engine, flies it on
    that engine in a pod of its own, which the caller deletes. Raises AssertionError unless
    the flight raises exactly EXPECTED[scenario], each within BOUND of its fault's start.
    Given an engine, it also raises it if the flight was not watched past its last fault, or
    its pod restarted: the scenarios that expect no alerts would otherwise pass.
    """
    cfg = load_sensors()
    faults = load_scenario(SCENARIOS / f"{scenario}.yaml", cfg)
    flight_id = start_pod(scenario, engine) if engine else start_flight(scenario)
    stamp = datetime.strptime(flight_id[:16], "%Y%m%dT%H%M%SZ")
    start = stamp.replace(tzinfo=UTC).timestamp()
    fault_start = start + min((f["startSecond"] for f in faults), default=0)
    # No faults: watch the whole flight, through every phase change.
    last = max(
        (f["startSecond"] + f["durationSeconds"] for f in faults),
        default=flight_seconds(cfg),
    )
    until = start + last + BOUND
    print(f"{scenario}: flight {flight_id}, {until - time.time():.0f} s", flush=True)
    appeared, answered = {}, 0.0
    while (now := time.time()) < until:
        try:
            for a in alerts(flight_id):
                appeared.setdefault((a["sensorId"], a["rule"], a["openedAt"]), now)
            answered = now
        except urllib.error.HTTPError as e:
            # A wrong key is a setup error, not a missed poll: without this, the
            # scenarios that expect no Alerts would pass.
            if e.code in (401, 403):
                raise
            print(f"{scenario}: GET /alerts failed: {e}", flush=True)
        except OSError as e:  # a missed poll only delays `appeared`
            print(f"{scenario}: GET /alerts failed: {e}", flush=True)
        time.sleep(1)
    if engine:
        assert answered >= start + last, (
            f"{scenario}: GET /alerts never answered after its last fault or flight ended"
        )
        count = "jsonpath={.status.containerStatuses[0].restartCount}"
        restarts = kubectl("get", f"pod/{pod_name(scenario, engine)}", "-o", count)
        assert restarts == "0", (
            f"{scenario}: its simulator restarted {restarts} time(s)"
        )
    rows = [
        (scenario, sensor, rule, opened / 1000 - fault_start, seen - fault_start)
        for (sensor, rule, opened), seen in sorted(appeared.items())
    ]
    got = sorted((sensor, rule) for _, sensor, rule, _, _ in rows)
    expected = sorted(
        (sensor.replace("engine-1.", f"engine-{engine or 1}."), rule)
        for sensor, rule in EXPECTED[scenario]
    )
    assert got == expected, f"{scenario}: alerts {got}"
    late = [r for r in rows if r[4] > BOUND]
    assert not late, f"{scenario}: alerts later than {BOUND} s: {late}"
    return rows


def print_table(rows: list[tuple]) -> None:
    print(
        f"{'scenario':<8}  {'sensor':<22}  {'rule':<14}  {'opened':>6}  {'appeared':>8}"
    )
    for scenario, sensor, rule, opened, seen in rows:
        print(
            f"{scenario:<8}  {sensor:<22}  {rule:<14}  {opened:>5.1f}s  {seen:>7.1f}s"
        )


def report_failure(scenario: str, engine: int, error: BaseException) -> None:
    """Names a failed scenario, with kubectl's error if it was one and its simulator's log."""
    output = getattr(error, "stderr", None) or ""
    try:
        output += kubectl("logs", f"pod/{pod_name(scenario, engine)}", "--tail=50")
    except subprocess.CalledProcessError as e:
        output += e.stderr or ""
    lines = [f"FAIL {scenario}: {type(error).__name__}: {error}"]
    lines += [f"{scenario}: | {line}" for line in output.splitlines()]
    print("\n".join(lines), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_context_option(parser)
    parser.add_argument("scenarios", nargs="*", choices=list(EXPECTED))
    args = parser.parse_args()
    use_context(args.context)
    flights = dict(enumerate(args.scenarios or EXPECTED, start=FIRST_ENGINE))
    passed = {}

    def fly(engine: int, scenario: str) -> None:
        try:
            passed[engine] = run_scenario(scenario, engine)
        except (
            AssertionError,
            OSError,
            subprocess.CalledProcessError,
            SystemExit,  # gateway() and alerts_url()
        ) as e:
            report_failure(scenario, engine, e)
        else:
            print(f"PASS {scenario}: {len(passed[engine])} alert(s)", flush=True)

    delete_pods()  # left by a run that was killed
    # Daemons, so an interrupted run does not wait for the flights to end. Any other
    # exception is a bug: its traceback names the thread, and the run still fails.
    threads = [
        threading.Thread(target=fly, args=flight, name=flight[1], daemon=True)
        for flight in flights.items()
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        delete_pods()
    print_table([row for engine in sorted(passed) for row in passed[engine]])
    return 0 if len(passed) == len(flights) else 1


if __name__ == "__main__":
    sys.exit(main())
