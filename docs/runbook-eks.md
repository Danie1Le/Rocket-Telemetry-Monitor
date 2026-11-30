# Runbook: the stack on a short-lived EKS cluster

This runs everything on a real EKS cluster in us-east-2 instead of `kind`. Unlike [the AWS runbook](runbook.md), it bills the account by the hour: the cluster, its nodes and their disks cost money while they exist. Bring it up, take the numbers, and **destroy it the same day**.

The scripts run Terraform and kubectl against your account. Each `terraform apply` and `terraform destroy` shows its plan and waits for you to type `yes`.

## Before

1. [ ] Reopen the AWS project if it was closed, then log in and export the session credentials as in steps 1 and 2 of [the AWS runbook](runbook.md).
2. [ ] In the console, open **Billing**, then **Credits**, and confirm the credits cover EKS and EC2 for the day. Do not apply anything until they do.
3. [ ] Make sure the three budgets from `terraform/bootstrap` exist (step 3 of [the AWS runbook](runbook.md)). On this run they mean different things, so the general advice in that runbook to destroy when a budget fires does not apply to all of them:
   - The zero-spend ($0.01) budget counts usage that credits pay for. EKS and EC2 bill by the hour, so it will fire during the run. That email is expected.
   - The credit-burn ($15) budget also counts usage that credits pay for. It is an early warning that the run is using more credits than planned. If it fires, check that you still need the cluster, and run `scripts/eks-down.sh` if you do not.
   - The one-dollar ($1) budget counts only charges that the credits do not cover, so it is the only one that means real money. If it fires, run `scripts/eks-down.sh` at once.
4. [ ] `terraform/main/terraform.tfvars` exists with `alert_email` set (step 4 of [the AWS runbook](runbook.md)). You need docker, kubectl, terraform and the aws CLI.
5. [ ] Run these preflight checks. Each one stops `terraform/eks` partway if it fails:
   - `aws sts get-caller-identity --query Arn --output text` must not be the root user (an ARN ending in `:root`). `terraform/eks` gives the caller cluster admin through an EKS access entry, and access entries cannot use the root user.
   - The EC2 quota for On-Demand Standard instances must be at least 4 vCPUs: `aws service-quotas get-service-quota --region us-east-2 --service-code ec2 --quota-code L-1216C47A --query Quota.Value`. If it is lower, request an increase in **Service Quotas** and wait for it before you continue.
   - In the console, open **AWS Settings** and make sure no spend limit is set close to the current spend. A spend limit works through an SCP that blocks `eks:CreateCluster` and `ec2:RunInstances` once it is reached.

## Up, bench, down

6. [ ] Run `scripts/eks-up.sh`. It checks your credentials and region, prints what it will create and asks you to type `yes`. Then it applies `terraform/main` with on-demand DynamoDB tables and `terraform/eks`, points kubectl at the cluster (context `eks-telemetry`), pushes the three images to ECR, installs Envoy Gateway and KEDA and applies `k8s/overlays/eks`. The pods get AWS access through EKS Pod Identity, so there is no access key to create or delete.
7. [ ] Confirm the SNS email subscriptions.
8. [ ] Optional, for manual `curl` checks only: there is no load balancer, so reach ingest through a port-forward, left running in a second shell. The benchmark in step 9 does not need it.
   ```bash
   svc=$(kubectl --context eks-telemetry -n envoy-gateway-system get service -o name \
     -l gateway.envoyproxy.io/owning-gateway-namespace=telemetry,gateway.envoyproxy.io/owning-gateway-name=telemetry)
   kubectl --context eks-telemetry -n envoy-gateway-system port-forward "$svc" 8080:80
   ```
9. [ ] Run the benchmark against the cluster. `--context` is a global option of `measure.py`, so it goes before the command:
   ```bash
   uv run --project simulator scripts/measure.py --context eks-telemetry sustained --rate 3 --duration 600
   uv run --project simulator scripts/measure.py --context eks-telemetry detection --runs 3
   uv run --project simulator scripts/measure.py --context eks-telemetry chaos --duration 300
   ```
   Chaos's admin steps (the queue's visibility timeout, counting what was stored) run on this machine with your own AWS credentials, because the processor's role can't do them. They need `sqs:GetQueueAttributes` and `sqs:SetQueueAttributes` on the queue, `dynamodb:Scan` on `readings` and `dynamodb:Query` on `alerts`.
   The tables are on-demand here, so there is no 20 WCU cap. Still run the throttle check loop from step 9 of [the AWS runbook](runbook.md) afterwards. Watch scaling with `kubectl --context eks-telemetry -n telemetry get hpa -w`.
10. [ ] Run `scripts/eks-down.sh`. It deletes the overlay, destroys `terraform/eks` and then `terraform/main`, and runs the cleanup check. If you destroy by hand, keep that order: `terraform/eks` first, then `terraform/main`.
11. [ ] Read the cleanup check output. It prints the account and every resource type it checked, and fails if anything is left: tagged resources, the demo IAM user, EKS clusters, EC2 instances, EBS volumes, load balancers, NAT gateways, Elastic IPs, `telemetry/*` ECR repositories, or `/aws/eks/*` log groups. The Pod Identity associations belong to the cluster and are deleted with it. If the check fails, delete what it lists and run `scripts/aws-cleanup-check.sh` again until it passes.
12. [ ] The next day, check **Billing** again for charges that credits did not cover.

## Notes

- `k8s/overlays/eks/eks.env` and `account.env` are generated and gitignored. To render the overlay offline, copy both `*.example` files without the suffix, then run `kubectl kustomize k8s/overlays/eks`.
- KEDA reads the queue depth with its own identity (`identityOwner: keda`). `terraform/eks` associates `keda/keda-operator` with the `telemetry-keda` role, which can only call `sqs:GetQueueAttributes` on the readings queue. KEDA does not use the processor's role.
- `terraform/eks` creates the Pod Identity associations before `scripts/eks-up.sh` installs KEDA and applies the overlay, so every pod starts with credentials and nothing needs a restart.
- If `scripts/eks-up.sh` stops partway, run `scripts/eks-down.sh` anyway. It skips the kubectl step when the cluster is not reachable.
