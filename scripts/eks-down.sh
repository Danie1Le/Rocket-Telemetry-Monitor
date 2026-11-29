#!/usr/bin/env bash
# Tears down what scripts/eks-up.sh created: the k8s/overlays/eks objects, then terraform/eks, then terraform/main,
# then runs scripts/aws-cleanup-check.sh. Each terraform destroy asks for its own "yes".
# Usage: scripts/eks-down.sh [--yes]   (--yes skips only this script's own question, never terraform's)
set -euo pipefail
cd "$(dirname "$0")/.."

case "${1:-}" in
  -h|--help) sed -n '2,4p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  --yes) yes=1 ;;
  "") yes=0 ;;
  *) echo "unknown argument: $1 (see --help)" >&2; exit 2 ;;
esac
for t in aws terraform kubectl; do command -v "$t" >/dev/null || { echo "$t not found" >&2; exit 1; }; done

CONTEXT=eks-telemetry
export AWS_REGION=us-east-2 AWS_DEFAULT_REGION=us-east-2
account=$(aws sts get-caller-identity --query Account --output text | tr -d '\r')
echo "Account $account, us-east-2: this deletes k8s/overlays/eks, destroys terraform/eks and terraform/main, then runs the cleanup check."
if [ "$yes" != 1 ]; then
  read -r -p "Type yes to continue: " answer || answer=
  [ "$answer" = yes ] || { echo "stopped: nothing was deleted"; exit 1; }
fi

# Delete the workloads while the cluster is still there. A cluster that is already gone, or env
# files that are missing, must not block the destroys below.
if [ -f k8s/overlays/eks/eks.env ] && [ -f k8s/overlays/eks/account.env ] &&
  kubectl --context "$CONTEXT" get namespace telemetry >/dev/null 2>&1; then
  kubectl --context "$CONTEXT" delete -k k8s/overlays/eks --ignore-not-found --wait=true ||
    echo "warning: kubectl delete failed; continuing with terraform destroy" >&2
else
  echo "skipping kubectl delete: no reachable $CONTEXT cluster with a telemetry namespace, or no generated env files"
fi

# init first: a run that stopped early may never have initialized a directory.
terraform -chdir=terraform/eks init -input=false
terraform -chdir=terraform/eks destroy
terraform -chdir=terraform/main init -input=false
terraform -chdir=terraform/main destroy -var dynamodb_billing_mode=PAY_PER_REQUEST
# The context points at a cluster that no longer exists.
kubectl config delete-context "$CONTEXT" >/dev/null 2>&1 || true

scripts/aws-cleanup-check.sh
