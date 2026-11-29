#!/usr/bin/env bash
# Run after `terraform destroy`. Exits non-zero, listing what is left, if any resource tagged
# Project=telemetry-monitor remains in us-east-2 (the kept bootstrap budgets aside), or the demo IAM user
# or any of its access keys exists, or anything billable from an EKS run is left in us-east-2 (queried by
# type, since EKS creates some resources untagged). Read-only.
# Usage: scripts/aws-cleanup-check.sh
set -euo pipefail

case "${1:-}" in
  -h|--help) sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  "") ;;
  *) echo "unknown argument: $1 (see --help)" >&2; exit 2 ;;
esac
command -v aws >/dev/null || { echo "aws not found" >&2; exit 1; }

# Fixed name from terraform/main/iam.tf; Terraform outputs are gone after destroy.
user=telemetry-monitor-demo
region=us-east-2
left=0
# Also fails fast on bad credentials, and shows which account was checked.
# tr: the Windows aws CLI ends text output with CRLF, and a stray \r would corrupt messages and make an empty list look non-empty.
account=$(aws sts get-caller-identity --query Account --output text | tr -d '\r')
echo "checking account $account, region $region"

# The bootstrap budgets carry the same tag and are kept on purpose until the account is closed.
arns=$(aws resourcegroupstaggingapi get-resources --region "$region" \
  --tag-filters Key=Project,Values=telemetry-monitor \
  --query 'ResourceTagMappingList[].ResourceARN' --output text | tr -d '\r')
arns=$(printf '%s' "$arns" | tr '\t' '\n' | grep -v ':budgets::' || true)
if [ -n "$arns" ]; then echo "tagged resources left in account $account:"; echo "$arns"; left=1; fi

# IAM is global and the tagging API can miss users, so ask IAM directly. Only NoSuchEntity means gone.
if err=$(aws iam get-user --user-name "$user" 2>&1 >/dev/null); then
  echo "IAM user left in account $account: $user"
  keys=$(aws iam list-access-keys --user-name "$user" --query 'AccessKeyMetadata[].AccessKeyId' --output text | tr -d '\r')
  if [ -n "$keys" ]; then echo "access keys left: $keys"; fi
  left=1
elif [[ $err != *NoSuchEntity* ]]; then
  echo "cannot check IAM user: $err" >&2
  exit 1
fi

# EKS run: query each billable type directly. `check LABEL aws ...` prints LABEL and anything the
# query returns. A failed query stops the script (set -e): unknown is not clean.
check() {
  local label=$1 raw out
  shift
  raw=$("$@" --output text)
  out=$(printf '%s' "$raw" | tr -d '\r' | tr '\t' '\n' | grep -v -x -e '' -e None || true)
  if [ -n "$out" ]; then echo "left: $label: ${out//$'\n'/ }"; left=1; else echo "none: $label"; fi
}
check "EKS clusters" aws eks list-clusters --region "$region" --query 'clusters[]'
check "EC2 instances not terminated" aws ec2 describe-instances --region "$region" \
  --filters Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped \
  --query 'Reservations[].Instances[].InstanceId'
check "EBS volumes" aws ec2 describe-volumes --region "$region" --query 'Volumes[].VolumeId'
check "load balancers (ALB/NLB)" aws elbv2 describe-load-balancers --region "$region" --query 'LoadBalancers[].LoadBalancerName'
check "classic load balancers" aws elb describe-load-balancers --region "$region" --query 'LoadBalancerDescriptions[].LoadBalancerName'
check "NAT gateways" aws ec2 describe-nat-gateways --region "$region" \
  --filter Name=state,Values=pending,available,deleting --query 'NatGateways[].NatGatewayId'
check "Elastic IPs" aws ec2 describe-addresses --region "$region" --query 'Addresses[].PublicIp'
check "ECR repositories telemetry/*" aws ecr describe-repositories --region "$region" \
  --query "repositories[?starts_with(repositoryName, 'telemetry/')].repositoryName"
# IAM is global; an IRSA provider's URL names the cluster's region.
check "EKS OIDC providers for $region" aws iam list-open-id-connect-providers \
  --query "OpenIDConnectProviderList[?contains(Arn, 'oidc.eks.$region.amazonaws.com')].Arn"
check "CloudWatch log groups /aws/eks/*" aws logs describe-log-groups --region "$region" \
  --log-group-name-prefix /aws/eks/ --query 'logGroups[].logGroupName'

if [ "$left" = 0 ]; then echo "clean: account $account has nothing tagged Project=telemetry-monitor in $region (budgets aside), no demo user or access keys, and none of the EKS resource types above"; fi
exit "$left"
