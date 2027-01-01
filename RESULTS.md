# Results

Every number here was measured and links to its raw output in `results/<date>/`. The numbers come
from the k6 scripts in `load/` and from `scripts/measure.py`, whose docstring explains each command
and what it counts. The two AWS rows are from the one-time AWS run in
[docs/runbook.md](docs/runbook.md) (step 9). That run used real SQS, DynamoDB and SNS in us-east-2,
with ingest, the processor, the simulator and KEDA still on the kind cluster. [See the AWS note](#aws-note).
The EKS rows are from one run of the whole stack on EKS in us-east-2
([docs/runbook-eks.md](docs/runbook-eks.md)), with k6 in the cluster. [See the EKS note](#eks-note).
Only the rows dated 2026-12-31 have the processor's calls to SQS, DynamoDB and Valkey batched, except
the "before" ramps. [See the batching note](#batched-note).

Every run before 2026-12-31 predates the one-second wait before a threshold or rate_of_change alert closes
(`normalSeconds` in `sensors.yaml`). Those runs were not repeated for it. No number here depends on when an alert
closes: detection uses `openedAt` and the alert's first appearance, chaos counts alerts, and each
spike stays far past its limits until it ends, so it is one alert per rule with or without the wait.

## Metrics

| Metric | Value | Environment | Date | Commit | Config | Hardware | Raw output |
|---|---|---|---|---|---|---|---|
| <a id="throughput"></a>Sustained readings/s (10 min, no 5xx, queue not growing; throttling not checkable on DynamoDB Local) | 1,500 (30 batches/s): k6 passed (0 non-2xx, 0 rejected, 0 dropped), nothing dead-lettered. Queue depth rises and falls in a 0-698 sawtooth as KEDA scales the processor between 1 and 5 replicas; the run counts as not growing because the last-minute mean (178.0) is at most the first-minute mean (236.6) + 10. [Every attempt](#sustained-attempts) | kind | 2026-11-10 | 4b5664e | `measure.py sustained --rate 30 --duration 600` (30 batches/s), on a new cluster | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-11-10/sustained-064954.json](results/2026-11-10/sustained-064954.json) ([k6](results/2026-11-10/sustained-064954-k6.txt)) |
| <a id="p95"></a>Ingest p95 latency at the sustained rate | 9.13 ms (max 47.3 ms) at 1,500 readings/s | kind | 2026-11-10 | 4b5664e | `measure.py sustained --rate 30 --duration 600` (30 batches/s), on a new cluster | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-11-10/sustained-064954.json](results/2026-11-10/sustained-064954.json) ([k6](results/2026-11-10/sustained-064954-k6.txt)) |
| <a id="ramp"></a>Ramp: highest step with no failures (readings/s) | 2,000 (40 batches/s) in both ramps, p95 14.5 / 13.3 ms. At 80 batches/s k6 dropped 404 / 73 batches | kind | 2026-11-10 | 4b5664e | `measure.py scale --steps 5,10,20,40,80 --step-seconds 120`, run twice | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [ramp 1](results/2026-11-10/scale-021913.json) ([k6](results/2026-11-10/scale-021913-k6.txt)), [ramp 2](results/2026-11-10/scale-023501.json) ([k6](results/2026-11-10/scale-023501-k6.txt)) |
| <a id="detect-spike"></a>Detection time, spike: median / max (10 runs) | openedAt 0.0 s / 0.0 s (threshold and rate_of_change; 0 by construction, [see note](#appeared)). In GET /alerts -0.6 s / -0.0 s by the host clock, which is clock offset, not a negative latency: [see note](#appeared) | kind | 2026-11-10 | 0707122 | `measure.py detection --runs 10`, on a new cluster | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-11-10/detection-095403.json](results/2026-11-10/detection-095403.json) |
| <a id="detect-dropout"></a>Detection time, dropout: median / max (10 runs) | openedAt 0.0 s / 0.0 s; in GET /alerts 2.3 s / 2.8 s | kind | 2026-11-10 | 0707122 | `measure.py detection --runs 10`, on a new cluster | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-11-10/detection-095403.json](results/2026-11-10/detection-095403.json) |
| <a id="detect-stuck"></a>Detection time, stuck: median / max (10 runs) | openedAt 0.0 s / 0.0 s; in GET /alerts 5.4 s / 5.9 s | kind | 2026-11-10 | 0707122 | `measure.py detection --runs 10`, on a new cluster | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-11-10/detection-095403.json](results/2026-11-10/detection-095403.json) |
| <a id="detect-drift"></a>Detection time, drift: median / max (10 runs) | openedAt 8.0 s / 8.0 s; in GET /alerts 11.5 s / 14.0 s | kind | 2026-11-10 | 0707122 | `measure.py detection --runs 10`, on a new cluster | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-11-10/detection-095403.json](results/2026-11-10/detection-095403.json) |
| <a id="scale-up"></a>KEDA scale-up: queue over target to second replica Ready | 21.6 s / 102.3 s (two ramps). In ramp 2 the queue passed 100 for one sample at 171 s and fell back before KEDA scaled; from its next crossing, 22.7 s | kind | 2026-11-10 | 4b5664e | `measure.py scale --steps 5,10,20,40,80 --step-seconds 120`, run twice | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [ramp 1](results/2026-11-10/scale-021913.json) ([k6](results/2026-11-10/scale-021913-k6.txt)), [ramp 2](results/2026-11-10/scale-023501.json) ([k6](results/2026-11-10/scale-023501-k6.txt)) |
| <a id="scale-down"></a>KEDA scale-down: queue drained to one replica | 44.6 s / 56.9 s (two ramps) | kind | 2026-11-10 | 4b5664e | `measure.py scale --steps 5,10,20,40,80 --step-seconds 120`, run twice | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [ramp 1](results/2026-11-10/scale-021913.json) ([k6](results/2026-11-10/scale-021913-k6.txt)), [ramp 2](results/2026-11-10/scale-023501.json) ([k6](results/2026-11-10/scale-023501-k6.txt)) |
| <a id="chaos"></a>Chaos: stored readings and alerts vs expected, pods killed | Pass: 15,000 / 15,000 stored `readings` items (3,000 batches x 5 sensors = 150,000 Readings) and 20 / 20 alerts (10 engines x threshold and rate_of_change), none missing or extra; 29 processor pods force-deleted; all 3,001 requests accepted (3,000 distinct batches, [see note](#chaos-note)); nothing dead-lettered | kind | 2026-11-10 | 0707122 | `measure.py chaos --duration 300` (10 batches/s, visibility timeout 5 s, one pod killed every 10 s), on a new cluster | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-11-10/chaos-101220.json](results/2026-11-10/chaos-101220.json) ([k6](results/2026-11-10/chaos-101220-k6.txt)) |
| <a id="aws-throughput"></a>Capped-rate 10 min run: readings/s, p95 | 150 (3 batches/s, 15 of the 20 WCU on the `readings` table, which throttles above 4 batches/s): k6 passed (1,800 / 1,800 batches accepted, 0 rejected, 0 failed requests, 0 dropped), p95 124.29 ms (median 72.21 ms, max 686.4 ms), nothing dead-lettered, 0 DynamoDB throttle events (CloudWatch, not saved: [see note](#aws-note)). Not sustained by `measure.py`'s rule: queue depth is a 0-146 sawtooth as KEDA scales the processor between 1 and 2 replicas, and the last-minute mean (101.6) is above the first-minute mean (8.8) + 10. [See note](#aws-note) | AWS | 2026-11-13 | c3b0806 | `measure.py sustained --rate 3 --duration 600` (3 batches/s), simulator scaled to 0; throttling from the runbook step 9 CloudWatch loop | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-11-13/sustained-024818.json](results/2026-11-13/sustained-024818.json) ([k6](results/2026-11-13/sustained-024818-k6.txt), [k6 summary](results/2026-11-13/sustained-024818-k6-summary.json)) |
| <a id="aws-detection"></a>Detection time per fault: median / max (**3 runs per fault**) | Spike (2 of 3 runs, [see note](#aws-note)): openedAt 0.0 s / 0.0 s, in GET /alerts 24.0 s / 26.4 s (threshold and rate_of_change). Dropout: openedAt 0.0 s / 0.0 s, in GET /alerts 15.1 s / 28.9 s. Stuck: openedAt 0.0 s / 0.0 s, in GET /alerts 5.5 s / 18.7 s. Drift: openedAt 8.0 s / 8.0 s, in GET /alerts 14.3 s / 14.7 s | AWS | 2026-11-13 | c3b0806 | `measure.py detection --runs 3`, right after the capped-rate run, simulator back at 1 replica | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-11-13/detection-032120.json](results/2026-11-13/detection-032120.json) |
| <a id="eks-throughput"></a>Sustained readings/s and p95 (10 min) | 2,000 (40 batches/s): k6 passed (24,001 / 24,001 requests accepted, 0 failed, 0 dropped), p95 11.27 ms (median 7.15 ms, max 104.9 ms), nothing dead-lettered, 0 DynamoDB throttle events (CloudWatch, not saved: [see note](#eks-note)). Queue not growing: first-minute mean 395.6, last-minute mean 343.0, max 1,237, with the processor at 5 replicas (KEDA's max) | EKS | 2026-11-30 | ca7b546 | `measure.py --context eks-telemetry sustained --rate 40 --duration 600`, tables on-demand | EKS 1.37, 2 x c7i-flex.large (2 vCPU, 4 GiB), us-east-2; k6 in the cluster | [results/2026-11-30/sustained-075504.json](results/2026-11-30/sustained-075504.json) ([k6](results/2026-11-30/sustained-075504-k6.txt)) |
| <a id="eks-ramp"></a>Ramp: highest step with no failures (readings/s) | 4,000 (80 batches/s, the top step): every step 0 failed, 0 dropped, p95 16.5 / 13.5 / 13.1 / 12.8 / 11.7 ms at 5 / 10 / 20 / 40 / 80 batches/s. At 80 batches/s ingest kept up but the processor did not: the queue reached 4,662 with 5 replicas and was first empty 136.1 s after the load stopped | EKS | 2026-11-30 | ca7b546 | `measure.py --context eks-telemetry scale --steps 5,10,20,40,80 --step-seconds 120` | EKS 1.37, 2 x c7i-flex.large (2 vCPU, 4 GiB), us-east-2; k6 in the cluster | [results/2026-11-30/scale-074103.json](results/2026-11-30/scale-074103.json) ([k6](results/2026-11-30/scale-074103-k6.txt)) |
| <a id="eks-scale"></a>KEDA scale-up and scale-down | Scale-up as `measure.py` counts it: 0.0 s, because the second replica was Ready before the sampled queue passed 100 ([see note](#eks-note)). KEDA's desired count to Ready: one sample (9.3 s for 1 to 2, 8.5 s for 2 to 5). Scale-down, queue drained to one replica: 46.8 s | EKS | 2026-11-30 | ca7b546 | `measure.py --context eks-telemetry scale --steps 5,10,20,40,80 --step-seconds 120` | EKS 1.37, 2 x c7i-flex.large (2 vCPU, 4 GiB), us-east-2; k6 in the cluster | [results/2026-11-30/scale-074103.json](results/2026-11-30/scale-074103.json) |
| <a id="eks-chaos"></a>Chaos: stored readings and alerts vs expected, pods killed | Pass: 15,005 / 15,005 stored `readings` items (3,001 batches x 5 sensors) and 20 / 20 alerts, none missing or extra; 21 processor pods force-deleted; all 3,001 requests accepted; nothing dead-lettered | EKS | 2026-11-30 | ca7b546 + the `measure.py` change merged with these results ([see note](#eks-note)) | `measure.py --context eks-telemetry chaos --duration 300` (10 batches/s, visibility timeout 5 s, one pod killed every 10 s) | EKS 1.37, 2 x c7i-flex.large (2 vCPU, 4 GiB), us-east-2; k6 in the cluster | [results/2026-11-30/chaos-081036.json](results/2026-11-30/chaos-081036.json) ([k6](results/2026-11-30/chaos-081036-k6.txt)) |
| <a id="eks-detection"></a>Detection time per fault: median / max (10 runs) | Spike: openedAt 0.0 s / 0.0 s, in GET /alerts 0.4 s / 1.1 s (threshold and rate_of_change). Dropout: 0.0 s / 0.0 s, in GET /alerts 2.3 s / 2.9 s. Stuck (9 of 10 runs, [see note](#eks-note)): 0.0 s / 0.0 s, in GET /alerts 5.9 s / 6.1 s. Drift: 8.0 s / 8.0 s, in GET /alerts 13.6 s / 14.0 s | EKS | 2026-11-30 | ca7b546 | `measure.py --context eks-telemetry detection --runs 10`, right after chaos | EKS 1.37, 2 x c7i-flex.large (2 vCPU, 4 GiB), us-east-2; k6 in the cluster | [results/2026-11-30/detection-092734.json](results/2026-11-30/detection-092734.json) |
| <a id="batched-throughput"></a>Batched calls: sustained readings/s and p95 (10 min) | 4,000 (80 batches/s): k6 passed (48,001 / 48,001 requests accepted, 0 failed, 0 dropped), p95 5.79 ms (median 3.11 ms, max 152.5 ms), nothing dead-lettered. Queue not growing by `measure.py`'s rule: first-minute mean 1,095.6, last-minute mean 360.0. The start-up peak (1,808) makes that rule easy to pass here. After it the queue is a sawtooth that empties each time, with peaks of 1,087 to 1,265 ([see note](#batched-note)) | kind | 2026-12-31 | 61b60c3 ([PR #88](https://github.com/Danie1Le/Rocket-Telemetry-Monitor/pull/88)) | `measure.py sustained --rate 80 --duration 600`, stores emptied first | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-12-31/sustained-131830.json](results/2026-12-31/sustained-131830.json) ([k6](results/2026-12-31/sustained-131830-k6.txt)) |
| <a id="batched-throughput-30"></a>Batched calls: the 2026-11-10 sustained rate again (10 min) | 1,500 (30 batches/s): k6 passed (18,001 / 18,001 requests accepted, 0 failed, 0 dropped), p95 6.06 ms (median 2.99 ms, max 128.9 ms), nothing dead-lettered. Queue not growing: first-minute mean 119.9, last-minute mean 22.0, max 356 | kind | 2026-12-31 | 61b60c3 ([PR #88](https://github.com/Danie1Le/Rocket-Telemetry-Monitor/pull/88)) | `measure.py sustained --rate 30 --duration 600`, right after the second ramp | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-12-31/sustained-125438.json](results/2026-12-31/sustained-125438.json) ([k6](results/2026-12-31/sustained-125438-k6.txt)) |
| <a id="batched-ramp"></a>Ramp before and after batched calls: largest queue, and time from the end of the load to an empty queue | Before: 7,933 / 7,360 messages, 226.1 s / 205.9 s. After: 1,016 / 1,270 messages, 6.1 s / 10.3 s (it depends on where in the sawtooth the load stops, [see note](#batched-note)). The queue before was still growing when the load stopped. Two ramps each. No step of any ramp failed or dropped a request, up to 4,000 readings/s (80 batches/s) | kind | 2026-12-31 | Before: 2fc5cd7. After: 61b60c3 ([PR #88](https://github.com/Danie1Le/Rocket-Telemetry-Monitor/pull/88)) | `measure.py scale --steps 5,10,20,40,80 --step-seconds 120`, in the order after, before, before, after, on one cluster | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | Before: [ramp 1](results/2026-12-31/scale-120452.json) ([k6](results/2026-12-31/scale-120452-k6.txt)), [ramp 2](results/2026-12-31/scale-122353.json) ([k6](results/2026-12-31/scale-122353-k6.txt)). After: [ramp 1](results/2026-12-31/scale-114631.json) ([k6](results/2026-12-31/scale-114631-k6.txt)), [ramp 2](results/2026-12-31/scale-124243.json) ([k6](results/2026-12-31/scale-124243-k6.txt)) |
| <a id="batched-chaos"></a>Batched calls: chaos, stored readings and alerts vs expected, pods killed | Pass: 15,005 / 15,005 stored `readings` items (3,001 batches x 5 sensors) and 20 / 20 alerts, none missing or extra; 29 processor pods force-deleted; all 3,001 requests accepted; nothing dead-lettered | kind | 2026-12-31 | 61b60c3 ([PR #88](https://github.com/Danie1Le/Rocket-Telemetry-Monitor/pull/88)) | `measure.py chaos --duration 300` (10 batches/s, visibility timeout 5 s, one pod killed every 10 s), on a new cluster | i7-9700F, 16 GB host; Docker Desktop 8 CPU, 7.7 GiB | [results/2026-12-31/chaos-114024.json](results/2026-12-31/chaos-114024.json) ([k6](results/2026-12-31/chaos-114024-k6.txt)) |
| <a id="coverage-rules"></a>Coverage, anomaly rules | 100% of statements (`rules.py`, 115) | local | 2026-11-10 | 0707122 | `cd processor && uv run pytest -q --cov=processor` (167 passed) | n/a | [results/2026-11-10/coverage-processor.txt](results/2026-11-10/coverage-processor.txt) |
| <a id="coverage"></a>Coverage, overall | Processor 99% of statements (378); ingest 97% of instructions, 79% of branches (JaCoCo) | local | 2026-11-10 | 0707122 | `cd processor && uv run pytest -q --cov=processor` (167 passed); `cd ingest && ./gradlew test jacocoTestReport -q` (32 passed) | n/a | [processor](results/2026-11-10/coverage-processor.txt), [ingest](results/2026-11-10/coverage-ingest.txt) |

Config names the command and its arguments (for example `measure.py sustained --rate 40`),
plus any setting changed from the committed one. Hardware is CPU, RAM and the Docker Desktop
resource limits. Scale-up and scale-down times on 2026-11-10 are sampled every ~3-4 s, so they are
+/- ~3-4 s. DynamoDB Local never throttles, so "no throttling" is only checkable on AWS.

The 2026-11-10 throughput, p95, ramp and scale rows ran at 4b5664e. The next commit, 0707122, changes only
when rate_of_change takes its baseline after a phase grace. It does not touch the ingest or queue
path. The load rows were not re-run at 0707122, so the claim that they still hold rests on the
diff and was not measured. The 2026-11-10 detection, chaos and processor coverage ran at 0707122. The ingest
coverage run (32 tests) was at 4b5664e and was not repeated, because 0707122 does not touch ingest.

<a id="chaos-note"></a>Chaos units: the stored `readings` table holds one item per sensor per
batch, so 15,000 items is 3,000 batches x 5 sensors, which is 150,000 Readings. k6 sent 3,001
requests (3,001 iterations at 10/s for 300 s, the first at t=0). In the raw k6 output, two of
them carry the same engine and second (engine-1005, 1794305688), so they share one batch key.
The expected count is per distinct key: 3,000 batches.

<a id="appeared"></a>Detection time runs from the fault's start (the flight start from the
Flight id, plus the fault's start second) to two points: the alert's openedAt, and the first
GET /alerts poll (every ~1 s) that showed the alert.

openedAt is event time (flight time, set in the cluster). For spike, dropout and stuck it is
0 s by construction, because the alert opens at the fault's first reading. It is not a latency.

"In GET /alerts" uses the host's clock, and the host and flight clocks differ by up to ~1 s.
The error goes one way. All 10 spike values are negative, and an alert cannot appear before its
fault, so the offset makes every "in GET /alerts" time read too low, including dropout, stuck
and drift. Read them as understated by up to ~1 s. The offset was not investigated and nothing
was re-run.

<a id="aws-note"></a>AWS run, 2026-11-13: the queue, tables and topic were real (SQS, DynamoDB
and SNS in us-east-2). Ingest, the processor, the simulator and KEDA ran on the local kind
cluster, as [docs/runbook.md](docs/runbook.md) designs it. Images were built from c3b0806. The
only local change during the run was a line-ending fix to `scripts/aws-key.sh`, which deploys
nothing ([PR #8](https://github.com/Danie1Le/Rocket-Telemetry-Monitor/pull/8), merged after the run as
cd3718c; the cleanup check ran unpatched).

The rate is capped at 3 batches/s (150 readings/s). The `readings` table has 20 provisioned WCU
and one batch writes 5 items, so it throttles above 4 batches/s. The simulator was scaled to 0
so it added no writes. Nothing throttled: the runbook's CloudWatch loop (Sum, period 60,
02:47:51Z to 03:24:25Z, re-run after CloudWatch's lag) gave 0 WriteThrottleEvents and 0
ReadThrottleEvents on both `readings` and `alerts`. Its output was not saved to `results/`.

The capped-rate run fails `measure.py`'s queue-not-growing check even though k6 passed. One
processor replica fell behind and the queue passed the KEDA target of 100 messages per replica.
KEDA asked for a second replica three times: about 177 s, 403 s and 599 s after the run
started, with the replica Ready 9-11 s later each time. The first two times, the two replicas
brought the queue back under 100 (to 2 the first time, 55 the second) and KEDA went back to one.
The third time, the load ended about 6 s after the second replica was Ready, and the queue
drained to 0 before KEDA went back to one. The queue was at 100 or more in 36 of the 125 samples
taken during the load, and was first empty 48 s after the load stopped.

The likely cause, not proven, is network round trips: the processor runs on the kind cluster on
the host and makes a round trip to us-east-2 for every SQS receive and delete and every DynamoDB
write, so one replica drains far fewer batches/s than it does against ElasticMQ and DynamoDB
Local in the cluster, where the kind setup held 30 batches/s at 4b5664e. The same round trip,
from ingest's send to SQS, likely explains the higher ingest p95 (124.29 ms against 9.13 ms on
kind at 4b5664e).

Detection ran right after, with the simulator back at 1 replica. Spike has only 2 of 3 runs:
run 2 saw no alert in GET /alerts before its poll window closed, 32 s after the fault started
(`spike: alerts []`). The likely cause is that the alerts appeared after the window, since run
1's appeared at 26.4 s; this was not confirmed. The GET /alerts times are slower and more
spread out than on kind (dropout median 15.1 s against 2.3 s, max 28.9 s), likely from the same
round trips. The [clock offset](#appeared) applies to them too. openedAt is event time and
matches kind.

The runbook's demo (step 8) also worked. A spike posted 75 s into a flight returned 202, GET
/alerts showed threshold and rate_of_change on `engine-1.chamber_temp` 5 s later, and the alert
email arrived. Afterwards `terraform destroy` removed 11 of 11 resources.
`scripts/aws-cleanup-check.sh` found no demo user or keys, and nothing tagged apart from the
bootstrap budgets, which were then destroyed too. The billing page showed $0.00. None of these
was saved to `results/`.

<a id="eks-note"></a>EKS run, 2026-11-30: everything ran on EKS 1.37 in us-east-2, built from
ca7b546 by [docs/runbook-eks.md](docs/runbook-eks.md). That meant 2 c7i-flex.large nodes in
public subnets (no NAT gateway, no load balancer), Pod Identity for ingest, the processor and
KEDA, on-demand tables, and k6 as a Pod reaching ingest through the Envoy Service. The ingest
p95 (11.27 ms at 2,000 readings/s) is close to kind's (9.13 ms at 1,500), unlike the
2026-11-13 run, where the services ran on the local kind cluster and made a round trip to us-east-2 for
every call.

Chaos first failed with AccessDenied before sending any load. It changes the queue's
visibility timeout and scans the `readings` table from inside the processor pod, and the
processor's role does not allow either. The role was left as it is. The `measure.py` change merged with these rows moves those two
steps to the host, using the operator's AWS credentials, on any context but kind. The chaos
row is from the run after that change, with the same images.

KEDA asked for a second replica before the sampled queue passed 100, so the scale-up time reads
0.0 s. KEDA and `measure.py` both count in-flight as well as visible messages. The likely cause, not
checked, is that the samples are too far apart to show when the queue first passed 100. The KEDA times in the row come
from the sampled desired and Ready counts. Samples were ~8.6 s apart here (median), against ~3-4 s on
kind, so they are +/- ~9 s.

Stuck has 9 of 10 runs. Run 2 saw no alert before its poll window closed (`stuck: alerts []`).
The cause was not looked into before the teardown.

Throttling: CloudWatch (Sum, period 60, 07:30Z to 09:50Z) had no WriteThrottleEvents,
ReadThrottleEvents or ThrottledRequests on `readings` or `alerts`, while `readings` had
ConsumedWriteCapacityUnits data for 130 minutes. That output was not saved to `results/`.
Afterwards `terraform destroy` removed 34 of 34 (EKS) and 11 of 11 (main) resources. A
by-type check found no EKS cluster, running instance, EBS volume, load balancer, NAT gateway,
Elastic IP, ECR repository, VPC, queue, table, topic, alarm or log group. Only the bootstrap
budgets were kept.

<a id="batched-note"></a>Batched calls, 2026-12-31: before is 2fc5cd7, the last commit before
[PR #83](https://github.com/Danie1Le/Rocket-Telemetry-Monitor/pull/83). After is 61b60c3, the head of
PR #88, which is PRs #83 to #88 together: the batched calls, and also the new `readings` key, shorter
state lifetimes and the `silence` rule. The effect of each was not measured on its own. All runs
used one kind cluster. ElasticMQ, DynamoDB Local and Valkey were restarted empty before each ramp but
the first, which followed the chaos run, and before the 80 batches/s run. The simulator ran throughout
and added about 1 batch/s.

At 80 batches/s the code before kept falling behind with 5 replicas, so a longer step would have left a
larger queue. It could not hold 40 batches/s either: with 5 replicas the queue grew from 832 to 1,514
and from 832 to 1,423 in that step. After the load it drained about 35 batches/s. With batched calls the queue is a sawtooth: one replica
falls behind, KEDA adds four, they empty the queue while the load runs, and KEDA goes back to one. So the
6.1 s and 10.3 s depend on where in the sawtooth the load stopped. From the peak until at most
1 message was left took 31 s and 27 s, with the load still running. The samples are ~5 s apart (median).
They often still show one Ready replica while the queue empties, probably because new replicas start
work before they count as Ready.

KEDA scale-up was 31.6 s / 41.3 s after and 45.7 s / 40.0 s before. Scale-down reads 0.0 s in both ramps
after, which is not a real time: the queue was empty before the added replicas counted as Ready. From the empty queue to the last return
to one replica took 60.2 s in both ramps after, against 45.0 s / 52.6 s before.

Compare these rows with each other, not with 2026-11-10. Docker's disk had moved from an SSD to a hard
disk since then, and the code before now passes the 80 batches/s step, where k6 dropped batches in
November. Why it passes now was not looked into. The host was short of memory: free RAM fell to 913 MB, and
was under 1 GB for part of every run but the chaos run and the first ramp of each version
([samples](results/2026-12-31/host-free-ram.csv): Unix time, free MB, CPU %).

<a id="sustained-attempts"></a>Every sustained attempt of 2026-11-10, in order. Only the last passed:

| Run | Rate (batches/s) | Cluster | Result |
|---|---|---|---|
| [sustained-025102](results/2026-11-10/sustained-025102.json) | 40 | after both ramps | Fail: 16 batches dropped, queue grew to 7,315 |
| [sustained-030625](results/2026-11-10/sustained-030625.json) | 30 | same cluster, after the run above | Fail: 13 batches dropped, queue grew to 3,550; after the load, 4,098 messages were dead-lettered |
| [sustained-061631](results/2026-11-10/sustained-061631.json) | 30 | new | Fail: 31 batches dropped (one request took 2.8 s); last-minute queue mean 382.2 vs 278.3 first, queue empty at the end |
| sustained-062820 | 30 | new | Lost: Docker Desktop's WSL VM crashed 42 s in; raw output discarded |
| [sustained-064954](results/2026-11-10/sustained-064954.json) | 30 | new | Pass |

Earlier detection and chaos attempts:

| Run | Commit | Cluster | Result |
|---|---|---|---|
| [detection-081113](results/2026-11-10/detection-081113.json) | 4b5664e | new | Fail, 39/40: dropout run 4 also raised a false `engine-1.valve_position` rate_of_change alert at ascent's grace end. Fixed by 0707122 |
| [chaos-095430](results/2026-11-10/chaos-095430-console.txt) | 0707122 | after detection-095403 | No result: k6 passed (3,000 / 3,000 accepted), then DynamoDB Local ran out of Java heap ([log](results/2026-11-10/chaos-095430-dynamodb.log)), was restarted by its liveness probe and lost its in-memory tables, so the stored counts could not be read |

## Reproduce

From the repo root, on the cluster from `scripts/kind-up.sh`:

```sh
uv run --project simulator scripts/measure.py scale --steps 5,10,20,40,80 --step-seconds 120
uv run --project simulator scripts/measure.py sustained --rate <highest passing step> --duration 600
uv run --project simulator scripts/measure.py detection --runs 10
uv run --project simulator scripts/measure.py chaos --duration 300
```

k6 runs as the `grafana/k6` Docker image on kind's Docker network, so nothing is installed on
the host. One batch is one engine's second: 5 sensors x 10 readings = 50 readings.
