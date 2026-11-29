"""Runs fault scenarios end to end (kind by default, any cluster with --context).

The default cluster is the kind cluster from scripts/kind-up.sh.

For each scenario: restart the simulator on it, read the new flight's id from its log, poll
GET /alerts through the Gateway, and assert the flight raises exactly the expected alerts.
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
# (sensorId, rule) of every alert a scenario's flight raises, and nothing else.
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


def start_flight(scenario: str) -> str:
    """Restarts the simulator on a scenario and returns the id of the flight it starts."""
    # restartedAt forces a new pod even when SCENARIO is unchanged (a repeated scenario).
    restarted = datetime.now(UTC).isoformat()
    path = f"/etc/telemetry/scenarios/{scenario}.yaml"
    template = {
        "metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": restarted}},
        "spec": {
            "containers": [
                {"name": "simulator", "env": [{"name": "SCENARIO", "value": path}]}
            ]
        },
    }
    patch = json.dumps({"spec": {"template": template}})
    kubectl("patch", "deployment/simulator", "-p", patch)
    kubectl("rollout", "status", "deployment/simulator", "--timeout=5m")
    # The old pod may still be terminating, and starting flights: read only the newest pod.
    newest = "--sort-by=.metadata.creationTimestamp"
    pods = kubectl("get", "pods", "-l", "app=simulator", "-o", "name", newest)
    pod = pods.split()[-1]
    for _ in range(60):
        if found := re.search(r"flight (\S+) started", kubectl("logs", pod)):
            return found[1]
        time.sleep(1)
    raise AssertionError(f"{pod} started no flight within 60 s")


def alerts(flight_id: str) -> list[dict]:
    request = urllib.request.Request(
        alerts_url() + flight_id, headers={"X-Api-Key": api_key()}
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def run_scenario(scenario: str) -> list[tuple]:
    """Flies one scenario; returns (scenario, sensorId, rule, opened, appeared) per alert.

    Raises AssertionError unless the flight raises exactly EXPECTED[scenario], each within
    BOUND of its fault's start.
    """
    cfg = load_sensors()
    faults = load_scenario(SCENARIOS / f"{scenario}.yaml", cfg)
    flight_id = start_flight(scenario)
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
    appeared = {}
    while (now := time.time()) < until:
        try:
            for a in alerts(flight_id):
                appeared.setdefault((a["sensorId"], a["rule"], a["openedAt"]), now)
        except urllib.error.HTTPError as e:
            # A wrong key is a setup error, not a missed poll: without this, the
            # scenarios that expect no Alerts would pass.
            if e.code in (401, 403):
                raise
            print(f"  GET /alerts failed: {e}", flush=True)
        except OSError as e:  # a missed poll only delays `appeared`
            print(f"  GET /alerts failed: {e}", flush=True)
        time.sleep(1)
    rows = [
        (scenario, sensor, rule, opened / 1000 - fault_start, seen - fault_start)
        for (sensor, rule, opened), seen in sorted(appeared.items())
    ]
    got = sorted((sensor, rule) for _, sensor, rule, _, _ in rows)
    assert got == sorted(EXPECTED[scenario]), f"{scenario}: alerts {got}"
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_context_option(parser)
    parser.add_argument("scenarios", nargs="*", choices=list(EXPECTED))
    args = parser.parse_args()
    use_context(args.context)
    rows, failed = [], []
    try:
        for scenario in args.scenarios or EXPECTED:
            try:
                scenario_rows = run_scenario(scenario)
            except AssertionError as e:
                print(f"FAIL {e}", flush=True)
                failed.append(scenario)
                continue
            print(f"PASS {scenario}: {len(scenario_rows)} alert(s)", flush=True)
            rows += scenario_rows
    finally:
        kubectl("set", "env", "deployment/simulator", "SCENARIO-")
    print_table(rows)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
