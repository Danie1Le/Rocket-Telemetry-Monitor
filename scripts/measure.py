"""Measures the numbers in RESULTS.md (kind by default, any cluster with --context).

The default cluster is the kind cluster from scripts/kind-up.sh; --context before the
command runs it on another (`measure.py --context eks-telemetry sustained --rate 3`). Every
command writes its raw output to results/<UTC date>/.

  scale [--steps 5,10,20,40] [--step-seconds 120]
      k6 ramp (load/ramp.js) of batches/s: p95, failures and dropped batches per step, with
      the queue depth and processor replicas sampled throughout, and KEDA scale-up and
      scale-down times.
  sustained --rate R [--duration 600]
      k6 at a constant rate (load/sustained.js), sampled the same way. The rate is sustained
      if k6 passes (no non-2xx, no rejected reading, no dropped batch) and the queue depth is
      flat: its last-minute average is at most its first-minute average + FLAT_TOLERANCE.
      DynamoDB Local never throttles, so throttling is checked on AWS only.
  detection [--runs 10] [scenario ...]
      flies each fault scenario N times through e2e.run_scenario(): median and max detection
      time from the fault's start to the alert's openedAt, and to when GET /alerts showed it.
  chaos [--duration 60] [--rate 10]
      sustained load in which every engine's chamber temperature spikes once, while a random
      processor pod is force-deleted every KILL_EVERY seconds and the queue's visibility
      timeout is cut to CHAOS_VISIBILITY seconds (restored afterwards). Expected: one
      `readings` item per sensor for each distinct (engine, second) batch that ingest
      accepted (202, nothing rejected), and exactly the spike scenario's alerts on each
      engine that had an accepted spiked batch. A silence alert that begins right after its
      engine's last accepted batch is left out: it says that the load stopped. Stored items
      and alerts must equal these,
      and every batch must have been accepted, or the expected counts are unsure. Missing
      and extra readings and alerts are reported separately.

Queue depth and replicas are sampled every ~3-4 s (SAMPLE_SECONDS plus the two kubectl
calls), so scale times are +/- ~3-4 s.

On kind (the default context, kind-telemetry), k6 runs in Docker (grafana/k6, nothing
installed on the host) on kind's Docker network and posts to the Gateway's NodePort, so the
same command works on Windows, macOS and Linux. Any other context (an EKS cluster, say) has no
kind network to join, so k6 runs in a Pod in the telemetry namespace instead (see ClusterK6)
and posts to the Gateway's Envoy Service by its in-cluster DNS name. Each results JSON records
the context, where k6 ran (and, in a Pod, its node and ingest's nodes) and the URL it posted
to under `environment`. Queue samples start once k6 runs, so a Pod's scheduling and image pull
are not part of the load window, and `loadEnd` is taken when k6 exits, before its files are
copied out.

On any context other than kind, chaos's admin steps (setting the queue's visibility timeout,
counting the stored readings and alerts) run on this host with your own AWS credentials, since
the processor's role is least privilege. They need sqs:GetQueueAttributes and
sqs:SetQueueAttributes on the queue, dynamodb:Scan on the readings table and dynamodb:Query on
the alerts table.

Run from the repo root:
  uv run --project simulator scripts/measure.py [--context C] <command> ...
"""

import argparse
import gzip
import json
import os
import random
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import e2e
from e2e import (
    EXPECTED,
    KIND_CONTEXT,
    add_context_option,
    alerts_via,
    api_key,
    gateway,
    kubectl,
    print_table,
    run_scenario,
    use_context,
)

from simulator.contracts import load_sensors
from simulator.flight import start_flight

ROOT = Path(__file__).resolve().parents[1]
K6 = "grafana/k6:2.3.0"
GATEWAY = "http://telemetry-control-plane:30080"
# Seconds the k6 Pod may live: a safety net if this script dies before deleting it.
K6_POD_SECONDS = 6 * 3600
# A Pod that waits for one of these will never start k6.
K6_STUCK = {"ErrImagePull", "ImagePullBackOff", "CreateContainerConfigError"}
# Seconds the k6 Pod may take to schedule, pull its image and start k6. An unschedulable
# Pod (say, Insufficient cpu) stays Pending forever, and activeDeadlineSeconds only counts
# once a kubelet has accepted it.
K6_START_SECONDS = 300
SAMPLE_SECONDS = 2
SETTLE_SECONDS = 600
FLAT_TOLERANCE = 10  # messages
KILL_EVERY = 10
CHAOS_VISIBILITY = 5
# Past every rule's grace after the flight's first second, so the spike can open alerts.
SPIKE_AT = 20
FAULTS = [scenario for scenario, alerts in EXPECTED.items() if alerts]

# Python run in a processor pod (in_processor), or on this host with the pod's queue and table
# names (as_operator). Both prepend PRELUDE.
PRELUDE = "import json, os, sys, boto3\n"
DEPTHS = """
sqs = boto3.client('sqs')
for queue in ('QUEUE_URL', 'DLQ_URL'):
    a = sqs.get_queue_attributes(QueueUrl=os.environ[queue], AttributeNames=['All'])
    a = a['Attributes']
    print(int(a['ApproximateNumberOfMessages']) + int(a['ApproximateNumberOfMessagesNotVisible']))
"""
VISIBILITY = """
sqs, url = boto3.client('sqs'), os.environ['QUEUE_URL']
if len(sys.argv) > 1:
    sqs.set_queue_attributes(QueueUrl=url, Attributes={'VisibilityTimeout': sys.argv[1]})
a = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=['VisibilityTimeout'])
print(a['Attributes']['VisibilityTimeout'])
"""
STORED = """
from boto3.dynamodb.conditions import Attr, Key
ddb, flight = boto3.resource('dynamodb'), sys.argv[1]
count, page = 0, {'FilterExpression': Attr('flightId').eq(flight), 'Select': 'COUNT'}
while True:
    response = ddb.Table(os.environ['READINGS_TABLE']).scan(**page)
    count += response['Count']
    if 'LastEvaluatedKey' not in response:
        break
    page['ExclusiveStartKey'] = response['LastEvaluatedKey']
# shortcut: one query page (1 MB) of alerts, far more than one flight raises.
alerts = ddb.Table(os.environ['ALERTS_TABLE']).query(
    KeyConditionExpression=Key('flightId').eq(flight))['Items']
print(json.dumps({'readings': count, 'alerts': sorted(
    [a['sensorId'], a['rule'], int(a['openedAt']) // 1000] for a in alerts)}))
"""


def in_processor(code: str, *args: str) -> str:
    for attempt in range(10):
        try:
            return kubectl(
                "exec",
                "deploy/processor",
                "--",
                "python",
                "-c",
                PRELUDE + code,
                *args,
            )
        except subprocess.CalledProcessError:
            if attempt == 9:
                raise
            time.sleep(3)  # during chaos the pod may be gone, or not started yet


OPERATOR_ENV = ("QUEUE_URL", "READINGS_TABLE", "ALERTS_TABLE")


def as_operator(code: str, *args: str) -> str:
    """Run an admin step (change the visibility timeout, scan the readings table).
    On kind the processor's emulator credentials allow anything, so it runs in the pod.
    On a real cluster the processor's role is least privilege (no SetQueueAttributes, no Scan),
    so it runs on this host with the operator's own AWS credentials and the pod's resource names."""
    if e2e.CONTEXT == KIND_CONTEXT:
        return in_processor(code, *args)
    names = in_processor(
        "print('\\n'.join(os.environ[n] for n in sys.argv[1:]))", *OPERATOR_ENV
    )
    env = os.environ | dict(zip(OPERATOR_ENV, names.split(), strict=True))
    # The queue URL names its region (https://sqs.<region>.amazonaws.com/...); boto3 reads
    # AWS_DEFAULT_REGION. crt: boto3 needs it for `aws login` credentials.
    env["AWS_DEFAULT_REGION"] = env["QUEUE_URL"].split("/")[2].split(".")[1]
    command = [
        "uv",
        "run",
        "--no-project",
        "--with",
        "boto3[crt]==1.44.15",
        "python",
        "-I",
        "-c",
    ]
    # Only stdout is captured, so boto3's errors (expired login, AccessDenied) reach the terminal.
    return subprocess.run(
        [*command, PRELUDE + code, *args],
        env=env,
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout


def new_prefix(name: str) -> Path:
    now = datetime.now(UTC)
    directory = ROOT / "results" / f"{now:%Y-%m-%d}"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{name}-{now:%H%M%S}"


def write(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2))
    print(f"wrote {path.relative_to(ROOT)}", flush=True)


def observe() -> dict:
    hpa, deploy = json.loads(
        kubectl("get", "hpa/keda-hpa-processor", "deploy/processor", "-o", "json")
    )["items"]
    queue, dlq = map(int, in_processor(DEPTHS).split())
    return {
        "t": time.time(),
        "queue": queue,
        "dlq": dlq,
        "desired": hpa["status"].get("desiredReplicas"),
        "ready": deploy["status"].get("readyReplicas", 0),
    }


def idle(s: dict) -> bool:
    return (s["queue"], s["desired"], s["ready"]) == (0, 1, 1)


def sample(stop: threading.Event, timeline: list) -> None:
    """One sample per ~3-4 s: SAMPLE_SECONDS plus the two kubectl calls."""
    while not stop.wait(SAMPLE_SECONDS):
        try:
            timeline.append(observe())
        except (
            subprocess.CalledProcessError
        ) as e:  # a missed sample only lowers resolution
            print(f"  sample failed: {e.stderr}", flush=True)


def k6_args(prefix: Path, script: str, raw: bool) -> list[str]:
    """k6's arguments. In Docker and in the Pod alike, /load holds load/*.js and k6 writes
    its files to /out."""
    return [
        "run",
        f"--summary-export=/out/{prefix.name}-k6-summary.json",
        *([f"--out=json=/out/{prefix.name}-k6.json.gz"] if raw else []),
        f"/load/{script}",
    ]


def docker_k6(prefix: Path, script: str, env: dict, raw: bool) -> list[str]:
    """The docker command that runs k6 on kind's network, writing into results/<date>/."""
    # As the caller's user on Linux, so results/ stays writable; Docker Desktop maps it.
    user = [f"--user={os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []
    return [
        "docker",
        "run",
        "--rm",
        f"--name={prefix.name}",
        "--network=kind",
        *user,
        "-v",
        f"{ROOT / 'load'}:/load:ro",
        "-v",
        f"{prefix.parent}:/out",
        "-e",
        f"BASE_URL={GATEWAY}",
        "-e",
        f"SENSORS={json.dumps(load_sensors())}",
        # Name only: docker copies the value from its own env, so the key stays off the
        # command line and out of the run's record.
        "-e",
        "INGEST_API_KEY",
        *(arg for k, v in env.items() for arg in ("-e", f"{k}={v}")),
        K6,
        *k6_args(prefix, script, raw),
    ]


def k6_pod(name: str, args: list[str], env: dict, base_url: str) -> dict:
    """The Pod that runs k6 in the cluster. load/*.js comes from the ConfigMap of the same
    name; the API key from the ingest-api-key Secret, so it is in no argv and no record."""
    # The restricted Pod Security Standard, which the namespace enforces.
    security = {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}
    out = {"name": "out", "mountPath": "/out"}
    key = {"secretKeyRef": {"name": "ingest-api-key", "key": "key"}}
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": e2e.NAMESPACE, "labels": {"app": "k6"}},
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": K6_POD_SECONDS,
            # Preferably away from ingest, so k6's CPU does not compete with what it
            # measures. Preferred, not required: a 2-node cluster still schedules it.
            "affinity": {
                "podAntiAffinity": {
                    "preferredDuringSchedulingIgnoredDuringExecution": [
                        {
                            "weight": 100,
                            "podAffinityTerm": {
                                "labelSelector": {"matchLabels": {"app": "ingest"}},
                                "topologyKey": "kubernetes.io/hostname",
                            },
                        }
                    ]
                }
            },
            # The image's user is 12345, so runAsNonRoot holds without a runAsUser.
            "securityContext": {
                "runAsNonRoot": True,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "k6",
                    "image": K6,
                    "args": args,
                    "env": [
                        {"name": "BASE_URL", "value": base_url},
                        {"name": "SENSORS", "value": json.dumps(load_sensors())},
                        {"name": "INGEST_API_KEY", "valueFrom": key},
                        *({"name": k, "value": v} for k, v in env.items()),
                    ],
                    "securityContext": security,
                    # No CPU limit: a throttled k6 would show up as ingest latency.
                    "resources": {
                        "requests": {"cpu": "500m", "memory": "256Mi"},
                        "limits": {"memory": "1Gi"},
                    },
                    "volumeMounts": [
                        {"name": "load", "mountPath": "/load", "readOnly": True},
                        out,
                    ],
                },
                {
                    # Keeps /out readable after k6 exits: `kubectl cp` needs a running
                    # container with tar, which the image's Alpine base has.
                    "name": "keep",
                    "image": K6,
                    "command": ["sleep", str(K6_POD_SECONDS)],
                    "securityContext": security,
                    "resources": {
                        "requests": {"cpu": "10m", "memory": "16Mi"},
                        "limits": {"cpu": "100m", "memory": "64Mi"},
                    },
                    "volumeMounts": [out],
                },
            ],
            "volumes": [
                {"name": "load", "configMap": {"name": name}},
                {"name": "out", "emptyDir": {}},
            ],
        },
    }


class ClusterK6:
    """k6 in a Pod in the telemetry namespace, for any context but kind's. It stands in for
    the docker Popen where load() and chaos's `during` use it: poll(), wait(timeout) and
    returncode, which is k6's exit code.

    k6 posts to the Gateway's Envoy Service by its in-cluster DNS name, so requests take the
    same Gateway hop as on kind (e2e.gateway() fails rather than fall back to ingest).
    collect() copies k6's log and files into results/<date>/ and delete() removes the Pod
    and its ConfigMap. `reason` is the k6 container's termination reason (Completed, Error,
    OOMKilled), also kept as environment["k6Reason"].
    """

    def __init__(self, prefix: Path, script: str, env: dict, raw: bool):
        self.prefix, self.name = prefix, f"k6-{prefix.name}"
        self.files = [f"{prefix.name}-k6-summary.json"]
        self.files += [f"{prefix.name}-k6.json.gz"] if raw else []
        self.returncode = self.reason = None
        target = gateway()
        # <service>.<namespace> resolves through the Pod's DNS search path whatever the
        # cluster domain. Envoy Gateway derives the Service name from the Gateway's
        # namespace and name, so it stays the same for as long as the Gateway exists.
        base_url = f"http://{target['service']}.{target['namespace']}:{target['port']}"
        self.environment = {
            "context": e2e.CONTEXT,
            "k6": "in-cluster",
            "baseUrl": base_url,
            "via": "gateway",
        }
        self.pod = k6_pod(self.name, k6_args(prefix, script, raw), env, base_url)

    def start(self) -> None:
        """Creates the ConfigMap and the Pod and waits until k6 runs, so scheduling and the
        image pull happen before load() starts its clock. Fails after K6_START_SECONDS with
        the Pod's conditions (e.g. Unschedulable: Insufficient cpu). Records the node k6 runs
        on and ingest's nodes, so a row shows whether k6 shared a node with ingest."""
        kubectl("create", "configmap", self.name, f"--from-file={ROOT / 'load'}")
        kubectl("create", "-f", "-", input=json.dumps(self.pod))
        deadline = time.time() + K6_START_SECONDS
        while self.state() not in ("running", "terminated"):
            if time.time() > deadline:
                conditions = kubectl(
                    "get", "pod", self.name, "-o", "jsonpath={.status.conditions}"
                )
                raise SystemExit(
                    f"pod {self.name} not running after {K6_START_SECONDS}s: {conditions}"
                )
            time.sleep(SAMPLE_SECONDS)
        node = kubectl("get", "pod", self.name, "-o", "jsonpath={.spec.nodeName}")
        ingest = kubectl(
            "get", "pods", "-l", "app=ingest", "-o", "jsonpath={..nodeName}"
        )
        self.environment["node"] = node
        self.environment["ingestNodes"] = sorted(set(ingest.split()))

    def state(self) -> str | None:
        """The k6 container's state; sets returncode once it has terminated."""
        try:
            pod = json.loads(kubectl("get", "pod", self.name, "-o", "json"))
        except subprocess.CalledProcessError as e:
            if "NotFound" in e.stderr:
                raise SystemExit(f"pod {self.name} is gone") from e
            print(f"  reading pod {self.name} failed: {e.stderr}", flush=True)
            return None
        status = pod["status"]
        for container in status.get("containerStatuses", []):
            if container["name"] != "k6":
                continue
            state = container["state"]
            if "terminated" in state:
                self.reason = state["terminated"].get("reason")
                self.environment["k6Reason"] = self.reason
                self.returncode = state["terminated"]["exitCode"]
                return "terminated"
            if state.get("waiting", {}).get("reason") in K6_STUCK:
                raise SystemExit(f"pod {self.name} cannot start k6: {state['waiting']}")
            return next(iter(state), None)
        if status.get("phase") == "Failed":  # e.g. past activeDeadlineSeconds
            raise SystemExit(f"pod {self.name} failed: {status.get('reason')}")
        return None

    def poll(self) -> int | None:
        if self.returncode is None:
            self.state()
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        end = None if timeout is None else time.time() + timeout
        while self.poll() is None:
            left = SAMPLE_SECONDS if end is None else end - time.time()
            if left <= 0:
                raise subprocess.TimeoutExpired(self.name, timeout)
            time.sleep(min(SAMPLE_SECONDS, left))
        return self.returncode

    def collect(self) -> None:
        """Writes what Docker's mounts and stdout would have: <prefix>-k6.txt and k6's files."""
        Path(f"{self.prefix}-k6.txt").write_text(kubectl("logs", self.name, "-c", "k6"))
        for file in self.files:
            # A relative local path from cwd: kubectl cp reads "C:\..." as a pod named C.
            source = f"{self.name}:/out/{file}"
            kubectl("cp", "-c", "keep", source, file, cwd=self.prefix.parent)

    def delete(self) -> None:
        """Removes the Pod (stopping k6 if it is still running) and its ConfigMap."""
        for kind in ("pod", "configmap"):
            try:
                kubectl("delete", kind, self.name, "--ignore-not-found", "--wait=false")
            except subprocess.CalledProcessError as e:  # never hide the run's own error
                print(f"  deleting {kind}/{self.name} failed: {e.stderr}", flush=True)


def load(script: str, name: str, env: dict, raw=False, during=lambda k6: None):
    """Waits for an empty queue and one processor replica, runs k6 on load/<script> while
    sampling, then samples on until that state is back. Returns the output prefix and the
    run's record."""
    prefix = new_prefix(name)
    env = {
        "FLIGHT_ID": start_flight(int(time.time()), random.Random()).flight_id,
        **{k: str(v) for k, v in env.items()},
    }
    deadline = time.time() + SETTLE_SECONDS
    while not idle(state := observe()):
        if time.time() > deadline:
            raise SystemExit(
                f"not idle after {SETTLE_SECONDS}s, not starting k6: {state}"
            )
        print(f"waiting for empty queue and one replica: {state}", flush=True)
        time.sleep(SAMPLE_SECONDS)
    timeline, stop = [], threading.Event()
    sampler = threading.Thread(target=sample, args=(stop, timeline))
    k6 = None
    print(f"{name}: k6 {script} {env}", flush=True)
    try:
        if e2e.CONTEXT == KIND_CONTEXT:
            sampler.start()
            start = time.time()
            environment = {
                "context": KIND_CONTEXT,
                "k6": "docker-on-kind",
                "baseUrl": GATEWAY,
                "via": "gateway",
            }
            with open(f"{prefix}-k6.txt", "w") as log:
                k6 = subprocess.Popen(
                    docker_k6(prefix, script, env, raw),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    env=os.environ | {"INGEST_API_KEY": api_key()},
                )
                during(k6)
                k6.wait()
            end = time.time()
        else:
            k6 = ClusterK6(prefix, script, env, raw)
            k6.start()
            # Sampling starts once k6 runs: idle samples taken while the Pod was scheduled
            # and its image pulled would otherwise land in sustained's first minute.
            sampler.start()
            start = time.time()
            environment = k6.environment
            during(k6)
            k6.wait()
            end = time.time()  # before collect(): copying k6's files out is not load
            if k6.returncode != 0:
                print(f"k6 terminated: {k6.reason} (exit {k6.returncode})", flush=True)
            k6.collect()
        while time.time() < end + SETTLE_SECONDS:
            last = timeline[-1] if timeline else {"t": 0}
            if last["t"] > end and idle(last):
                break
            time.sleep(SAMPLE_SECONDS)
    finally:
        if isinstance(k6, ClusterK6):
            k6.delete()
        elif k6 and k6.poll() is None:  # an exception escaped: never leave k6 running
            subprocess.run(
                ["docker", "kill", prefix.name], check=False, capture_output=True
            )
            k6.wait()
        stop.set()
        if sampler.is_alive():  # never started if k6 never ran
            sampler.join()
    record = {
        "script": script,
        "env": env,
        "k6": K6,
        "k6Exit": k6.returncode,
        "start": start,
        "loadEnd": end,
        "timeline": timeline,
        "environment": environment,
    }
    return prefix, record


def scaling(record: dict) -> dict:
    """Seconds from the queue first passing KEDA's target per replica to a second replica
    Ready (scale-up), and from the queue draining after the load to one replica (down).
    Resolution is the sampling cadence, ~3-4 s."""
    target = int(
        kubectl(
            "get",
            "scaledobject/processor",
            "-o",
            "jsonpath={.spec.triggers[0].metadata.queueLength}",
        )
    )
    timeline = record["timeline"]

    def first(after, test):
        return next((s["t"] for s in timeline if s["t"] >= after and test(s)), None)

    over = first(0, lambda s: s["queue"] > target)
    up = over and first(over, lambda s: s["ready"] > 1)
    drained = first(record["loadEnd"], lambda s: s["queue"] == 0)
    down = up and drained and first(drained, lambda s: s["ready"] == 1)
    return {
        "queueTarget": target,
        "maxReady": max((s["ready"] for s in timeline), default=0),
        "scaleUpSeconds": up and round(up - over, 1),
        "scaleDownSeconds": down and round(down - drained, 1),
    }


def steps(prefix: Path) -> list[dict]:
    """Per ramp step from the k6 summary: rate, p95 (ms), failed share, dropped batches."""
    metrics = json.loads(Path(f"{prefix}-k6-summary.json").read_text())["metrics"]
    rows = []
    for name, m in metrics.items():
        if name.startswith("http_req_duration{scenario:rate_"):
            step = name[len("http_req_duration") :]
            rows.append(
                {
                    "batchesPerSecond": int(step[len("{scenario:rate_") : -1]),
                    "p95Ms": round(m["p(95)"], 1),
                    "failed": metrics[f"http_req_failed{step}"]["value"],
                    "dropped": metrics[f"dropped_iterations{step}"]["count"],
                }
            )
    return sorted(rows, key=lambda r: r["batchesPerSecond"])


def scale(step_list: str, step_seconds: int) -> int:
    env = {"STEPS": step_list, "STEP_SECONDS": step_seconds}
    prefix, record = load("ramp.js", "scale", env)
    record |= {"steps": steps(prefix), "scaling": scaling(record)}
    write(Path(f"{prefix}.json"), record)
    for row in record["steps"]:
        print(row)
    print(record["scaling"])
    return record["k6Exit"]


def sustained(rate: int, duration: int) -> int:
    prefix, record = load(
        "sustained.js", "sustained", {"RATE": rate, "DURATION": f"{duration}s"}
    )
    # Only the load window: no sample from before k6 ran, nor from the drain after.
    timeline = [
        s for s in record["timeline"] if record["start"] <= s["t"] <= record["loadEnd"]
    ]
    queue = [s["queue"] for s in timeline]
    first = [s["queue"] for s in timeline if s["t"] < record["start"] + 60]
    last = [s["queue"] for s in timeline if s["t"] > record["loadEnd"] - 60]
    # Averages of the first and last minute; a run under 2 minutes has overlapping windows.
    first_mean = statistics.fmean(first) if first else 0
    last_mean = statistics.fmean(last) if last else 0
    flat = last_mean <= first_mean + FLAT_TOLERANCE
    record["queueDepth"] = {
        "first": queue[:1],
        "last": queue[-1:],
        "max": max(queue, default=0),
        "firstMinuteMean": round(first_mean, 1),
        "lastMinuteMean": round(last_mean, 1),
        "flat": flat,
    }
    passed = record["k6Exit"] == 0 and flat
    write(Path(f"{prefix}.json"), record | {"passed": passed})
    print(f"k6 exit {record['k6Exit']}, queue depth {record['queueDepth']}")
    print("PASS" if passed else "FAIL")
    return 0 if passed else 1


def detection(runs: int, scenarios: list[str]) -> int:
    rows, raw, failures = [], [], []
    try:
        for scenario in scenarios or FAULTS:
            for run in range(1, runs + 1):
                try:
                    found = run_scenario(scenario)
                except AssertionError as e:
                    print(f"FAIL {e}", flush=True)
                    failures.append({"scenario": scenario, "run": run, "error": str(e)})
                    continue
                rows += found
                raw += [
                    dict(
                        zip(
                            ("scenario", "sensorId", "rule", "opened", "appeared"),
                            r,
                            strict=True,
                        )
                    )
                    | {"run": run}
                    for r in found
                ]
    finally:
        kubectl("set", "env", "deployment/simulator", "SCENARIO-")
    summary = []
    for key in sorted({(r["scenario"], r["sensorId"], r["rule"]) for r in raw}):
        mine = [r for r in raw if (r["scenario"], r["sensorId"], r["rule"]) == key]
        summary.append(
            dict(zip(("scenario", "sensorId", "rule"), key, strict=True))
            | {"runs": len(mine)}
            | {
                f"{field}{stat.__name__.title()}": round(
                    stat(r[field] for r in mine), 1
                )
                for field in ("opened", "appeared")
                for stat in (statistics.median, max)
            }
        )
    environment = {"context": e2e.CONTEXT, "alerts": alerts_via()}
    write(
        Path(f"{new_prefix('detection')}.json"),
        {
            "runs": runs,
            "rows": raw,
            "failures": failures,
            "summary": summary,
            "environment": environment,
        },
    )
    print_table(rows)
    for row in summary:
        print(row)
    return 1 if failures else 0


def expected(prefix: Path) -> dict:
    """What ingest accepted, from k6's raw output: see `chaos` in the module docstring."""
    accepted, spiked, last, unsure = set(), set(), {}, 0
    with gzip.open(f"{prefix}-k6.json.gz", "rt") as f:
        for line in f:
            point = json.loads(line)
            # One check per batch: 1 if ingest answered 202 and rejected no reading.
            if point["type"] != "Point" or point["metric"] != "checks":
                continue
            meta = point["data"]["metadata"]
            if not point["data"]["value"]:
                unsure += 1
                continue
            engine, second = meta["engineId"], int(meta["second"])
            accepted.add((engine, second))
            last[engine] = max(last.get(engine, 0), second)
            if meta["spike"] == "true":
                spiked.add(engine)
    sensors = len(load_sensors()["sensorTypes"])
    alerts = sorted(
        [f"{engine}.{sensor_id.split('.', 1)[1]}", rule]
        for engine in spiked
        for sensor_id, rule in EXPECTED["spike"]
    )
    return {
        "readings": len(accepted) * sensors,
        "alerts": alerts,
        "lastSeconds": last,
        # Not 202, or some reading rejected: ingest may or may not have queued them.
        "unsure": unsure,
    }


def under_load(alerts: list, last_seconds: dict) -> list:
    """[sensorId, rule] of each stored alert, without the silence of an engine that begins
    one second after its last accepted batch."""
    return [
        [sensor, rule]
        for sensor, rule, opened in alerts
        if rule != "silence" or opened != last_seconds.get(sensor, 0) + 1
    ]


def chaos(duration: int, rate: int) -> int:
    kills = []

    def kill(k6):
        while True:
            try:
                return k6.wait(timeout=KILL_EVERY)
            except subprocess.TimeoutExpired:
                pass
            pods = kubectl(
                "get",
                "pods",
                "-l",
                "app=processor",
                "--field-selector=status.phase=Running",
                "-o",
                "name",
            ).split()
            if not pods:  # all restarting: skip this kill
                continue
            pod = random.choice(pods)
            kubectl("delete", pod, "--grace-period=0", "--force", "--wait=false")
            kills.append({"t": time.time(), "pod": pod})
            print(f"  killed {pod}", flush=True)

    visibility = as_operator(VISIBILITY).strip()
    as_operator(VISIBILITY, str(CHAOS_VISIBILITY))
    try:
        env = {"RATE": rate, "DURATION": f"{duration}s", "SPIKE_AT": SPIKE_AT}
        prefix, record = load("sustained.js", "chaos", env, raw=True, during=kill)
    finally:
        as_operator(VISIBILITY, visibility)
    want = expected(prefix)
    got = json.loads(as_operator(STORED, record["env"]["FLIGHT_ID"]))
    got["alerts"] = under_load(got["alerts"], want["lastSeconds"])
    dlq = [s["dlq"] for s in record["timeline"]]
    wanted, stored = (
        Counter(map(tuple, want["alerts"])),
        Counter(map(tuple, got["alerts"])),
    )
    diff = {
        "missingAlerts": sorted((wanted - stored).elements()),
        "extraAlerts": sorted((stored - wanted).elements()),
        "readingsDelta": got["readings"] - want["readings"],  # stored minus expected
    }
    passed = (
        want["unsure"] == 0
        and not diff["missingAlerts"]
        and not diff["extraAlerts"]
        and diff["readingsDelta"] == 0
    )
    record |= {
        "visibilityTimeout": CHAOS_VISIBILITY,
        "kills": kills,
        "expected": want,
        "stored": got,
        "diff": diff,
        "dlqAdded": dlq[-1] - dlq[0],
        "passed": passed,
    }
    write(Path(f"{prefix}.json"), record)
    print(f"expected {want}\nstored   {got}\ndiff     {diff}")
    print(f"{len(kills)} pods killed, {record['dlqAdded']} messages dead-lettered")
    print("PASS" if passed else "FAIL")
    return 0 if passed else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    # Global, before the command: the context selects the cluster for every command.
    add_context_option(parser)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("scale")
    p.add_argument("--steps", default="5,10,20,40")
    p.add_argument("--step-seconds", type=int, default=120)
    p = commands.add_parser("sustained")
    p.add_argument("--rate", type=int, required=True)
    p.add_argument("--duration", type=int, default=600)
    p = commands.add_parser("detection")
    p.add_argument("--runs", type=int, default=10)
    p.add_argument("scenarios", nargs="*", choices=FAULTS)
    p = commands.add_parser("chaos")
    p.add_argument("--duration", type=int, default=60)
    p.add_argument("--rate", type=int, default=10)
    args = parser.parse_args()
    use_context(args.context)
    if args.command == "scale":
        return scale(args.steps, args.step_seconds)
    if args.command == "sustained":
        return sustained(args.rate, args.duration)
    if args.command == "detection":
        return detection(args.runs, args.scenarios)
    return chaos(args.duration, args.rate)


if __name__ == "__main__":
    sys.exit(main())
