# Telemetry Monitor

[![ci](https://github.com/Danie1Le/Rocket-Telemetry-Monitor/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Danie1Le/Rocket-Telemetry-Monitor/actions/workflows/ci.yml?query=branch%3Amain)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**[Live demo](https://danie1le.github.io/Rocket-Telemetry-Monitor/)**: it runs in your browser and replays the recorded EKS run. Or open it with a Fault already on the way: [vibration drifts](https://danie1le.github.io/Rocket-Telemetry-Monitor/?fault=drift&speed=4) (at 4×), [fuel flow sticks](https://danie1le.github.io/Rocket-Telemetry-Monitor/?fault=stuck).

Telemetry Monitor is a small streaming pipeline that watches telemetry from a simulated launch vehicle and raises Alerts when it detects anomalies.

https://github.com/user-attachments/assets/5f6dad95-3433-41ab-9fbf-59a20f1614b6

The video shows the EKS run of 2026-11-30. Every number in it comes from the [EKS rows in RESULTS.md](RESULTS.md#eks-note). [Download the video](docs/img/demo.mp4).

**[Watch the full film](https://danie1le.github.io/Rocket-Telemetry-Monitor/media/telemetry-monitor-film.mp4)** (60 s, narrated): the same EKS run as a briefing, with the 10-minute load run and the chaos run kept separate. [Subtitles](https://danie1le.github.io/Rocket-Telemetry-Monitor/media/telemetry-monitor-film.en.srt), [credits](https://danie1le.github.io/Rocket-Telemetry-Monitor/media/telemetry-monitor-film-CREDITS.txt).

The simulator posts sensor Readings over HTTP. An ingest service (Java) validates them and queues them on SQS. A processor (Python) stores them in DynamoDB, runs anomaly Rules and records Alerts, which `GET /alerts` serves. Everything runs on Kubernetes (kind), with the queue, tables and topics emulated locally. The same manifests can also target real AWS.

The project is a worked example of:

- a Java and a Python service behind shared JSON-schema contracts
- autoscaling on queue depth with KEDA
- at-least-once processing made safe by idempotent writes and a reorder buffer ([ADR 0001](docs/adr/0001-reorder-buffer-for-rule-evaluation.md))
- load, detection-time and chaos measurements, each linked to its raw output ([Results](#results))

To run it, start with [Local loop (kind)](#local-loop-kind). Terms such as Reading, Batch, Flight, Phase, Fault and Alert are defined in [GLOSSARY.md](GLOSSARY.md). Design decisions are in [docs/adr/](docs/adr/).

```mermaid
flowchart LR
    client([Client])
    subgraph k8s["Kubernetes (kind)"]
        sim[simulator]
        gw[Envoy Gateway]
        ing["ingest<br/>(Java)"]
        proc["processor<br/>(Python)"]
        keda[KEDA]
        valkey[(Valkey)]
    end
    subgraph aws["AWS, or local emulators"]
        sqs[/"SQS readings"/]
        dlq[/"SQS DLQ"/]
        ddb[("DynamoDB<br/>readings, alerts")]
        sns["SNS alerts"]
    end
    email(["Email (AWS only)"])

    sim -->|"POST /readings (Batch)<br/>X-Api-Key"| ing
    client -->|"GET /alerts<br/>X-Api-Key"| gw
    gw --> ing
    ing --> sqs
    sqs -.->|"failed repeatedly"| dlq
    sqs -->|"poll, delete"| proc
    proc -.->|"poison messages"| dlq
    keda -.->|"reads queue depth"| sqs
    keda -.->|"scales"| proc
    proc <-->|"Rule state"| valkey
    proc --> ddb
    proc --> sns
    sns --> email
    ing -->|"read Alerts"| ddb
```

## Results

Measured on a local kind cluster, and once with real AWS queues and tables (last bullet). [RESULTS.md](RESULTS.md) has the hardware, commands and raw output.

- [4,000 readings/s sustained for 10 minutes](RESULTS.md#batched-throughput), with a 5.79 ms p95 ingest latency.
- In a [2-minute step at that rate](RESULTS.md#batched-ramp), the older code's queue reached 7,933 and 7,360 messages and was still growing when the load stopped. With PRs #83 to #88, mainly batched calls in the processor, it peaked at 1,016 and 1,270 and emptied during the load. In the 10-minute run it peaked at 1,808.
- Before the batching, in two ramps, KEDA added a processor replica [21.6 s and 102.3 s after the queue passed its target](RESULTS.md#scale-up), and [drained back to one in 44.6 s and 56.9 s](RESULTS.md#scale-down). In the second ramp the queue crossed the target briefly and fell back first; from its next crossing, scale-up took 22.7 s.
- Before the batching, alerts appeared in `GET /alerts` [2.3 s (dropout)](RESULTS.md#detect-dropout), [5.4 s (stuck)](RESULTS.md#detect-stuck) and [11.5 s (drift)](RESULTS.md#detect-drift) after the fault starts. These are medians of 10 runs, understated by up to about 1 s ([see the note](RESULTS.md#appeared)).
- [No lost or extra readings or alerts](RESULTS.md#batched-chaos) with 29 processor pods force-deleted during a 5-minute load.
- [100% statement coverage of the anomaly rules](RESULTS.md#coverage-rules), and [99% of processor statements and 97% of ingest instructions](RESULTS.md#coverage), on 2026-11-10.
- [On AWS](RESULTS.md#aws-throughput), also before the batching, with real SQS, DynamoDB and SNS and the services still on kind, 150 readings/s (3 batches/s, under the 200 readings/s limit of the 20 WCU table) were accepted with no failures and no throttling. The queue was not flat, though ([see the note](RESULTS.md#aws-note)).

### Results in pictures

[scripts/plot_results.py](scripts/plot_results.py) draws these charts from the raw files in `results/` (`uv run scripts/plot_results.py`). All of them are from before the batching.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/kind-scaling-dark.svg">
  <img src="docs/img/kind-scaling-light.svg" alt="Line chart of queue depth and a step chart of Ready processor replicas over the 600 s kind sustained run at 30 batches/s: the queue rises and falls in a sawtooth up to 698 messages while KEDA moves the processor between 1 and 5 replicas; the last-minute mean queue depth (178.0) is below the first-minute mean (236.6).">
</picture>

kind, 30 batches/s for 10 minutes: KEDA scales between 1 and 5 replicas and the queue does not grow ([throughput row](RESULTS.md#throughput)).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/aws-scaling-dark.svg">
  <img src="docs/img/aws-scaling-light.svg" alt="Line chart of queue depth and a step chart of Ready processor replicas over the 600 s AWS capped-rate run at 3 batches/s, with the KEDA target of 100 messages per replica as a horizontal line: the queue climbs past 100 three times, KEDA adds a second replica each time, and the queue peaks at 146.">
</picture>

AWS, 3 batches/s for 10 minutes: one replica falls behind and KEDA adds a second three times ([AWS capped-rate row](RESULTS.md#aws-throughput), [note](RESULTS.md#aws-note)).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/detection-dark.svg">
  <img src="docs/img/detection-light.svg" alt="Dot plot of the time from each fault's start until GET /alerts showed the alert, median and max, kind (10 runs) against AWS (3 runs). Spike: kind -0.6 / -0.0 s, AWS 24.0 / 26.4 s (2 of 3 runs). Dropout: kind 2.3 / 2.8 s, AWS 15.1 / 28.9 s. Stuck: kind 5.4 / 5.9 s, AWS 5.5 / 18.7 s. Drift: kind 11.5 / 14.0 s, AWS 14.3 / 14.7 s.">
</picture>

Detection time in `GET /alerts`, kind against AWS ([kind rows](RESULTS.md#detect-spike), [AWS row](RESULTS.md#aws-detection)). The kind spike times are below 0 s because of clock offset ([see the note](RESULTS.md#appeared)).

<img src="docs/img/aws-alerts-table.png" alt="AWS DynamoDB console, alerts table scan: 2 items returned, both for one flight, opened in the ascent phase on a chamber_temp sensor, one by the rate_of_change rule and one by the threshold rule.">

The runbook demo's spike raised two Alerts (threshold and rate_of_change), shown here in the real DynamoDB `alerts` table. The scan time is console local time (UTC-8), which is 02:47Z on November 13 ([AWS note](RESULTS.md#aws-note)).

<img src="docs/img/aws-readings-writes.png" alt="AWS DynamoDB console metrics for the readings table: write usage against the 20 provisioned WCU line, and the write throttled requests and throttled events panels showing no data.">

The `readings` table's write usage against its 20 provisioned WCU, with no throttled requests or events ([AWS capped-rate row](RESULTS.md#aws-throughput)). The axis is UTC. The 31.6 peak near 02:44Z came before the measured run (02:48-03:21Z). It is the processor draining a backlog that built up while it crash-looped on a bad credential ([PR #8](https://github.com/Danie1Le/Rocket-Telemetry-Monitor/pull/8)). DynamoDB burst capacity absorbed every excursion above 20 WCU, with 0 throttle events.

## Layout

| Path | What |
|---|---|
| `simulator/` | Python. Flies Flights, injects Faults from `scenarios/` or `POST /faults` |
| `ingest/` | Java (Spring Boot). Validates Batches, drops Corrupt readings, queues to SQS, serves `GET /alerts` |
| `processor/` | Python. Stores Readings, runs the Rules, records Alerts, publishes to SNS |
| `contracts/`, `sensors.yaml`, `scenarios/` | Shared config and JSON schemas, no shared code |
| `k8s/` | Base manifests, `local` (emulators) and `aws` overlays |
| `terraform/` | `bootstrap` (budgets), `main` (queues, tables, topics, demo IAM user) and `eks` (a one-day EKS cluster) |
| `load/`, `scripts/` | k6 scripts and the scripts below |
| `docs/adr/`, `docs/runbook.md` | Decisions and the one-time AWS deploy |

## Prerequisites

Docker, `kind`, `kubectl`, [uv](https://docs.astral.sh/uv/) (Python 3.14), and a JDK (the Gradle wrapper provisions Java 25). Terraform and the AWS CLI only for the AWS runbook.

## Local loop (kind)

```bash
scripts/kind-up.sh
uv run --project simulator scripts/e2e.py [scenario ...]
uv run --project simulator scripts/measure.py <command>
scripts/kind-down.sh
```

`kind-up.sh` creates the cluster, builds the images and starts the emulators, with ingest at http://localhost:8080. `e2e.py` flies every Scenario, or only those you name, and checks their Alerts. `measure.py` takes one of the commands below; its docstring explains them.

| Command | Takes | Success looks like |
|---|---|---|
| `kind-up.sh` | 3 to 5 minutes on a CI runner, longer on a slow connection | The last line starts with `Ready:`, and `curl http://localhost:8080/actuator/health` says `"status":"UP"` |
| `e2e.py` | 1.5 to 3.5 minutes per Scenario, up to 14 minutes for all six | `PASS <scenario>` for each Scenario, then a table of the Alerts and their detection times |
| `measure.py sustained --rate 30` | 10 minutes of load | `PASS` on the last line. A slower machine may need a lower rate |
| `measure.py scale` | 8 minutes of load | One line per step with nothing failed or dropped, then the scale-up and scale-down times |
| `measure.py detection` | About 70 minutes (10 runs of 4 Scenarios) | No `FAIL` line, then the median and maximum times |
| `measure.py chaos` | 1 minute of load | `PASS` on the last line |
| `kind-down.sh` | Under a minute | `kind get clusters` no longer lists `telemetry` |

`sustained`, `scale` and `chaos` also wait for an empty queue and a single processor replica, before and after the load, for up to 10 minutes each time.

Stopping an engine in mid-Flight raises a critical `silence` Alert about 40 seconds later. Load that stops within about 140 seconds, such as `chaos`, does that for each of its engines, because all of it is one Flight. So does restarting the simulator. This is correct, but on AWS each of these Alerts sends an email. `chaos` leaves them out of its count.

`GET /alerts` returns a Flight's Alerts. Both `GET /alerts` and `POST /readings` need the `X-Api-Key` header. `scripts/kind-up.sh` generates the key into the Secret `ingest-api-key`. Only `/actuator/health` (and its `liveness` and `readiness` groups) is open; no other Actuator endpoint is exposed. In the example below, `curl -H @-` reads the header from stdin, which keeps the key off the command line.

This prints the id of the latest Flight:

```bash
kubectl --context kind-telemetry -n telemetry logs deploy/simulator | awk '/ started$/ {id=$4} END {print id}'
```

Put it in place of `<id>`:

```bash
key=$(kubectl --context kind-telemetry -n telemetry get secret ingest-api-key -o jsonpath='{.data.key}' | base64 -d)
curl -H @- "http://localhost:8080/alerts?flightId=<id>" <<<"X-Api-Key: $key"
```

A normal Flight raises no Alerts, so the answer is `[]`. To see some, fly the `spike` Scenario with `e2e.py` and use the Flight id it prints.

## Run one service on the host

`docker compose up -d` starts only the emulators: ElasticMQ (SQS, 9324), DynamoDB Local (8000), moto (SNS, 5000), Valkey (6379), and an `init` container that creates the `readings` and `alerts` tables and the `alerts` topic. The tables are ready when `docker compose logs init` ends with `topic alerts ok`. Start the services after that, each in its own terminal at the repo root.

The processor answers its health check on port 8080, so ingest runs on 8090 here. The kind cluster also uses 8080: delete it first.

Ingest will not start without a key, so this makes one and prints it. The simulator needs the same key. Ingest's other defaults already point at the emulators. It is up when it logs `Started IngestApplication`:

```bash
docker compose up -d
export INGEST_API_KEY=$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')
echo "$INGEST_API_KEY"
(cd ingest && SERVER_PORT=8090 ./gradlew bootRun)
```

The processor has no defaults, so set all of these. It is running when `curl -i http://localhost:8080/healthz` answers 200. If it logs `Could not connect to the endpoint URL`, the emulators are not up:

```bash
export AWS_DEFAULT_REGION=us-east-2 AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local
export AWS_ENDPOINT_URL_SQS=http://localhost:9324
export AWS_ENDPOINT_URL_DYNAMODB=http://localhost:8000
export AWS_ENDPOINT_URL_SNS=http://localhost:5000
export QUEUE_URL=http://localhost:9324/000000000000/telemetry-readings
export DLQ_URL=http://localhost:9324/000000000000/telemetry-readings-dlq
export READINGS_TABLE=readings ALERTS_TABLE=alerts
export ALERTS_TOPIC_ARN=arn:aws:sns:us-east-2:123456789012:alerts
export VALKEY_URL=redis://localhost:6379/0
uv run --project processor python -m processor
```

The simulator logs `flight <id> started`, then sends one Batch a second. With `SCENARIO=scenarios/spike.yaml` set, every Flight raises two Alerts about a minute in:

```bash
export INGEST_API_KEY=<the key printed above>
INGEST_URL=http://localhost:8090/readings uv run --project simulator python -m simulator
```

Read a Flight's Alerts on port 8090, with the same key:

```bash
curl -H @- "http://localhost:8090/alerts?flightId=<id>" <<<"X-Api-Key: <key>"
```

Stop each service with Ctrl+C, then run `docker compose down`.

## Tests

```bash
(cd simulator && uv run pytest)
(cd processor && uv run pytest -m "not integration")
(cd processor && uv run pytest -m integration)
(cd ingest && ./gradlew spotlessCheck test)
(cd ingest && ./gradlew integrationTest)
```

The two integration suites use Testcontainers: they need Docker, but not `docker compose`. Each command takes about a minute or less on a CI runner. pytest ends with `passed`, Gradle with `BUILD SUCCESSFUL`.

## CI

`.github/workflows/ci.yml` runs on every push: ruff, pytest with coverage gates (simulator, processor), Gradle checks (ingest) and terraform fmt/validate/tflint. The Testcontainers integration tests (processor), `integrationTest` (ingest) and the image builds run on pull requests only. The `kind` e2e run is on pull requests, pushes to `main` and manual runs.

## Limitations

- **Some silent engines raise no Alert.** An engine that sends nothing for 40 seconds in mid-Flight raises one ([ADR 0003](docs/adr/0003-silent-engines-are-found-by-the-poll-loop.md)). Not covered are a shorter silence, one in the last 40 seconds of a Flight, an engine that never sent anything, one that was silent and is back before the processor has caught up after an outage, and any engine while the queue never catches up.
- **An Alert can stay open.** An engine that has gone silent sends nothing that could close its Sensors' open Alerts. An Alert still open when its Flight ends stays open too.
- **A lost Batch delays Alerts.** Rules check an engine's Batches in order. If one is lost, the later ones wait up to about 40 seconds for it, and so do their Alerts.
- **Very late Readings raise no Alerts.** Readings that reach the processor more than about 6 hours late, as after a long outage, are stored but not checked.
- **One problem can raise several Alerts.** An Alert closes when the Readings return to normal, so a problem that comes and goes can open a new one.
- **Few Alerts are emailed.** Only critical ones are (`chamber_temp`, `tank_pressure` and a silent engine), and only when they open, not when they close. After an email, the same Sensor or engine sends no other for 10 minutes, whatever the Rule or Flight. Locally, no email is sent at all.

## More

- [RESULTS.md](RESULTS.md): measured numbers, each with how it was measured
- [docs/runbook.md](docs/runbook.md): the one-time deploy to real AWS
- CLAUDE.md and docs/agents/ configure the AI coding agents used to build the project.
