# Runbook: the stack on a short-lived EKS cluster

This runs everything on a real EKS cluster in us-east-2 instead of `kind`. Unlike [the AWS runbook](runbook.md), it bills the account by the hour: the cluster, its nodes and their disks cost money while they exist. Bring it up, take the numbers, and **destroy it the same day**.

The scripts run Terraform and kubectl against your account. Each `terraform apply` and `terraform destroy` shows its plan and waits for you to type `yes`.

## Before

1. [ ] Reopen the AWS project if it was closed, then log in and export the session credentials as in steps 1 and 2 of [the AWS runbook](runbook.md).
2. [ ] In the console, open **Billing**, then **Credits**, and confirm the credits cover EKS and EC2 for the day. Do not apply anything until they do.
3. [ ] Make sure the $1 actual-charge budget from `terraform/bootstrap` exists (step 3 of [the AWS runbook](runbook.md)), so a real charge sends an email.
4. [ ] `terraform/main/terraform.tfvars` exists with `alert_email` set (step 4 of [the AWS runbook](runbook.md)). You need docker, kubectl, terraform and the aws CLI.

## Up, bench, down

5. [ ] Run `scripts/eks-up.sh`. It checks your credentials and region, prints what it will create and asks you to type `yes`. Then it applies `terraform/main` with on-demand DynamoDB tables and `terraform/eks`, points kubectl at the cluster (context `eks-telemetry`), pushes the three images to ECR, installs Envoy Gateway and KEDA and applies `k8s/overlays/eks`. The pods get AWS access through IRSA, so there is no access key to create or delete.
6. [ ] Confirm the SNS email subscriptions.
7. [ ] There is no load balancer, so reach ingest through a port-forward. Leave it running in a second shell:
   ```bash
   svc=$(kubectl --context eks-telemetry -n envoy-gateway-system get service -o name \
     -l gateway.envoyproxy.io/owning-gateway-namespace=telemetry,gateway.envoyproxy.io/owning-gateway-name=telemetry)
   kubectl --context eks-telemetry -n envoy-gateway-system port-forward "$svc" 8080:80
   ```
8. [ ] Run the benchmark against the cluster. `measure.py` takes the kube context:
   ```bash
   uv run --project simulator scripts/measure.py --context eks-telemetry sustained --rate 3 --duration 600
   uv run --project simulator scripts/measure.py --context eks-telemetry detection --runs 3
   ```
   The tables are on-demand here, so there is no 20 WCU cap. Still run the throttle check loop from step 9 of [the AWS runbook](runbook.md) afterwards. Watch scaling with `kubectl --context eks-telemetry -n telemetry get hpa -w`.
9. [ ] Run `scripts/eks-down.sh`. It deletes the overlay, destroys `terraform/eks` and then `terraform/main`, and runs the cleanup check.
10. [ ] Read the cleanup check output. It prints the account and every resource type it checked, and fails if anything is left: tagged resources, the demo IAM user, EKS clusters, EC2 instances, EBS volumes, load balancers, NAT gateways, Elastic IPs, `telemetry/*` ECR repositories, the cluster's OIDC provider, or `/aws/eks/*` log groups. If it fails, delete what it lists and run `scripts/aws-cleanup-check.sh` again until it passes.
11. [ ] The next day, check **Billing** again for charges that credits did not cover.

## Notes

- `k8s/overlays/eks/eks.env` and `account.env` are generated and gitignored. To render the overlay offline, copy both `*.example` files without the suffix, then run `kubectl kustomize k8s/overlays/eks`.
- KEDA reads the queue with the processor's IAM role. It uses its own service account token to assume that role, so the role must also trust `system:serviceaccount:keda:keda-operator`.
- If `scripts/eks-up.sh` stops partway, run `scripts/eks-down.sh` anyway. It skips the kubectl step when the cluster is not reachable.
