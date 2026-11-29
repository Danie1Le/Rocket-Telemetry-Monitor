#!/usr/bin/env bash
# Deploys the whole stack to a short-lived EKS cluster in us-east-2. This bills the AWS account: run scripts/eks-down.sh the same day.
# Applies terraform/main (on-demand tables) and terraform/eks, pushes the three images to ECR, installs Envoy Gateway and KEDA,
# and applies k8s/overlays/eks. It asks before creating anything, and each terraform apply still asks for its own "yes".
# Usage: scripts/eks-up.sh [--yes]   (--yes skips only this script's own question, never terraform's)
# Needs the aws CLI (logged in to the project account), terraform, docker and kubectl. See docs/runbook-eks.md.
set -euo pipefail
cd "$(dirname "$0")/.."

case "${1:-}" in
  -h|--help) sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  --yes) yes=1 ;;
  "") yes=0 ;;
  *) echo "unknown argument: $1 (see --help)" >&2; exit 2 ;;
esac

REGION=us-east-2
CONTEXT=eks-telemetry
# One source of truth for the add-on versions: the pins in scripts/kind-up.sh.
ENVOY_GATEWAY=$(sed -n 's/^ENVOY_GATEWAY=//p' scripts/kind-up.sh)
KEDA=$(sed -n 's/^KEDA=//p' scripts/kind-up.sh)
[ -n "$ENVOY_GATEWAY" ] && [ -n "$KEDA" ] || { echo "cannot read the version pins from scripts/kind-up.sh" >&2; exit 1; }

# Preflight: tools, credentials, region.
for t in aws terraform docker kubectl; do command -v "$t" >/dev/null || { echo "$t not found" >&2; exit 1; }; done
docker info >/dev/null 2>&1 || { echo "docker is not running" >&2; exit 1; }
# tr: the Windows aws CLI ends text output with CRLF.
account=$(aws sts get-caller-identity --query Account --output text | tr -d '\r')
cli_region=${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null | tr -d '\r' || true)}}
if [ -n "$cli_region" ] && [ "$cli_region" != "$REGION" ]; then
  echo "the aws CLI region is $cli_region; everything here is $REGION (unset it or set AWS_REGION=$REGION)" >&2; exit 1
fi
export AWS_REGION=$REGION AWS_DEFAULT_REGION=$REGION

cat <<EOF
Account $account, region $REGION. This creates, and bills to this account:
  terraform/main  SQS queues, DynamoDB tables (PAY_PER_REQUEST), SNS topics, alarms, the demo IAM user (no access key)
  terraform/eks   the EKS cluster and its nodes, ECR repositories, the IRSA roles and OIDC provider
  then            pushes 3 images to ECR, installs Envoy Gateway $ENVOY_GATEWAY and KEDA $KEDA, applies k8s/overlays/eks
No NAT gateway and no load balancer. Destroy it the same day: scripts/eks-down.sh
EOF
if [ "$yes" != 1 ]; then
  read -r -p "Type yes to continue: " answer || answer=
  [ "$answer" = yes ] || { echo "stopped: nothing was created"; exit 1; }
fi

# Both applies show their plan and wait for "yes" (no -auto-approve).
terraform -chdir=terraform/main init -input=false
terraform -chdir=terraform/main apply -var dynamodb_billing_mode=PAY_PER_REQUEST
terraform -chdir=terraform/eks init -input=false
terraform -chdir=terraform/eks apply

# One assignment per output: a failed `terraform output` inside other arguments would not trip set -e.
main() { terraform -chdir=terraform/main output -raw "$1"; }
eks() { terraform -chdir=terraform/eks output -raw "$1"; }
queue=$(main readings_queue_url)
dlq=$(main dlq_url)
topic=$(main alerts_topic_arn)
tf_region=$(eks region)
ingest_role=$(eks ingest_role_arn)
processor_role=$(eks processor_role_arn)
kubeconfig_cmd=$(eks update_kubeconfig_command)
ecr_json=$(terraform -chdir=terraform/eks output -json ecr_repository_urls)
[ "$tf_region" = "$REGION" ] || { echo "terraform/eks region is $tf_region, expected $REGION" >&2; exit 1; }

# Run the output command as words, never through eval.
read -r -a argv <<<"$kubeconfig_cmd"
[ "${argv[*]:0:3}" = "aws eks update-kubeconfig" ] || { echo "unexpected update_kubeconfig_command: $kubeconfig_cmd" >&2; exit 1; }
"${argv[@]}"
k() { kubectl --context "$CONTEXT" "$@"; }
k get nodes

# Without jq: pull one service's URL out of the output's JSON map, then check its shape.
ecr_url() {
  local url
  url=$(printf '%s\n' "$ecr_json" | sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p")
  [[ $url =~ ^[0-9]{12}\.dkr\.ecr\.$REGION\.amazonaws\.com/[a-z0-9/_.-]+$ ]] || { echo "bad ECR URL for $1: '$url'" >&2; return 1; }
  printf '%s' "$url"
}
simulator_repo=$(ecr_url simulator)
ingest_repo=$(ecr_url ingest)
processor_repo=$(ecr_url processor)

# The password goes through the pipe only, never a command line or disk.
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${ingest_repo%%/*}"
# A new tag per run, so the Deployments roll to it and the base's IfNotPresent pulls it.
tag=$(date -u +%Y%m%d%H%M%S)
for s in simulator ingest processor; do
  repo_var=${s}_repo
  docker build -t "telemetry/$s:local" -f "$s/Dockerfile" .
  docker tag "telemetry/$s:local" "${!repo_var}:$tag"
  docker push "${!repo_var}:$tag"
done

# Envoy Gateway's release manifest also installs the Gateway API CRDs.
k apply --server-side -f "https://github.com/envoyproxy/gateway/releases/download/$ENVOY_GATEWAY/install.yaml"
k -n envoy-gateway-system wait deployment/envoy-gateway --for=condition=Available --timeout=10m
k apply --server-side -f "https://github.com/kedacore/keda/releases/download/$KEDA/keda-${KEDA#v}.yaml"
# KEDA trades its own web identity token for the processor role (identityOwner: workload), so its
# ServiceAccount needs an IRSA annotation for the webhook to mount that token, and the processor
# role must trust system:serviceaccount:keda:keda-operator. A restart picks up the token.
k -n keda annotate serviceaccount keda-operator "eks.amazonaws.com/role-arn=$processor_role" --overwrite
k -n keda rollout restart deployment/keda-operator
k -n keda wait deployment --all --for=condition=Available --timeout=10m

# sensors.yaml lives outside k8s/, as in scripts/kind-up.sh. The emulator ConfigMaps are kind-only.
k create namespace telemetry --dry-run=client -o yaml | k apply -f -
k -n telemetry create configmap sensors --from-file=sensors.yaml --dry-run=client -o yaml | k apply -f -
scripts/ingest-key.sh "$CONTEXT"

printf 'TELEMETRY_QUEUE_URL=%s\nQUEUE_URL=%s\nDLQ_URL=%s\nALERTS_TOPIC_ARN=%s\n' "$queue" "$queue" "$dlq" "$topic" > k8s/overlays/eks/eks.env
printf 'SIMULATOR_IMAGE=%s\nINGEST_IMAGE=%s\nPROCESSOR_IMAGE=%s\nINGEST_ROLE_ARN=%s\nPROCESSOR_ROLE_ARN=%s\n' \
  "$simulator_repo:$tag" "$ingest_repo:$tag" "$processor_repo:$tag" "$ingest_role" "$processor_role" > k8s/overlays/eks/account.env

# A LoadBalancer Service would create a billable cloud load balancer: refuse to apply one.
rendered=$(kubectl kustomize k8s/overlays/eks)
if grep -q 'type: LoadBalancer' <<<"$rendered"; then echo "k8s/overlays/eks renders a LoadBalancer Service: not applying" >&2; exit 1; fi
k apply -f - <<<"$rendered"
for d in $(k -n telemetry get deployments -o name); do k -n telemetry rollout status "$d" --timeout=10m; done
k -n telemetry wait gateway/telemetry --for=condition=Programmed --timeout=10m
lbs=$(k get services -A -o jsonpath='{range .items[?(@.spec.type=="LoadBalancer")]}{.metadata.namespace}/{.metadata.name} {end}')
[ -z "$lbs" ] || { echo "LoadBalancer Service(s) in the cluster: $lbs; run scripts/eks-down.sh" >&2; exit 1; }

cat <<EOF
Ready. There is no load balancer: reach ingest through a port-forward to the Envoy Service:
  kubectl --context $CONTEXT -n envoy-gateway-system port-forward \\
    "\$(kubectl --context $CONTEXT -n envoy-gateway-system get service -o name \\
      -l gateway.envoyproxy.io/owning-gateway-namespace=telemetry,gateway.envoyproxy.io/owning-gateway-name=telemetry)" 8080:80
  curl http://localhost:8080/actuator/health
Destroy it today: scripts/eks-down.sh
EOF
