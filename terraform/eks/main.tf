# A short-lived EKS cluster for one run of the stack, destroyed the same day. It uses the queues,
# tables and topic from terraform/main: apply main first. Destroy terraform/eks first, then terraform/main:
# with main gone, the remote state has no outputs and this stack can no longer plan a destroy.
#
# EKS creates some resources outside this state: the node EC2 instances and their EBS root volumes
# (through the node group's Auto Scaling group), the ENIs of the nodes, pods and control plane, and
# the cluster security group. Destroying the node group and the cluster removes them. No load balancer
# is created: the stack has no LoadBalancer Service or Ingress, so nothing makes an ELB.
#
# Plain resources rather than the community VPC and EKS modules: two public subnets and one node group
# are short enough to read here, and every billable resource stays visible in this directory.

data "terraform_remote_state" "main" {
  backend = "local"

  config = {
    path = "${path.module}/../main/terraform.tfstate"
  }
}

data "aws_availability_zones" "available" {
  state = "available"
}

data "aws_caller_identity" "current" {}

# The caller is usually an assumed role; access entries need the role's ARN, not the session's.
data "aws_iam_session_context" "current" {
  arn = data.aws_caller_identity.current.arn
}

locals {
  main = data.terraform_remote_state.main.outputs
}

# Public subnets only: nodes reach ECR, EKS, SQS, DynamoDB and SNS through the internet gateway,
# so there is no NAT gateway to pay for by the hour. EKS requires subnets in two AZs.
resource "aws_vpc" "eks" {
  cidr_block           = "10.0.0.0/16"
  enable_dns_hostnames = true

  tags = { Name = "telemetry-eks" }
}

resource "aws_subnet" "public" {
  count = 2

  vpc_id                  = aws_vpc.eks.id
  cidr_block              = cidrsubnet(aws_vpc.eks.cidr_block, 8, count.index)
  availability_zone       = data.aws_availability_zones.available.names[count.index]
  map_public_ip_on_launch = true

  tags = { Name = "telemetry-eks-public-${count.index}" }
}

resource "aws_internet_gateway" "eks" {
  vpc_id = aws_vpc.eks.id
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.eks.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.eks.id
  }
}

resource "aws_route_table_association" "public" {
  count = 2

  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

resource "aws_eks_cluster" "telemetry" {
  name = "telemetry"
  # In standard support until 2027-12-01, and the version kind runs (k8s/kind.yaml).
  version  = "1.37"
  role_arn = aws_iam_role.cluster.arn

  # The add-ons below are installed as managed add-ons instead, so vpc-cni starts with network policy on.
  bootstrap_self_managed_addons = false

  access_config {
    authentication_mode = "API"
    # The access entry below grants the same thing explicitly; both at once would conflict.
    bootstrap_cluster_creator_admin_permissions = false
  }

  vpc_config {
    subnet_ids             = aws_subnet.public[*].id
    endpoint_public_access = true
  }

  # Never bill extended support if the cluster outlives the version's standard support.
  upgrade_policy {
    support_type = "STANDARD"
  }

  depends_on = [aws_iam_role_policy_attachment.cluster]
}

resource "aws_eks_access_entry" "caller" {
  cluster_name  = aws_eks_cluster.telemetry.name
  principal_arn = data.aws_iam_session_context.current.issuer_arn
}

resource "aws_eks_access_policy_association" "caller" {
  cluster_name  = aws_eks_cluster.telemetry.name
  principal_arn = aws_eks_access_entry.caller.principal_arn
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"

  access_scope {
    type = "cluster"
  }
}

# vpc-cni must be running before nodes can become Ready; coredns needs nodes to schedule on.
# enableNetworkPolicy makes the NetworkPolicies in k8s/base enforced. eks-pod-identity-agent serves
# the pod roles in iam.tf.
resource "aws_eks_addon" "before_nodes" {
  for_each = {
    "vpc-cni"                = jsonencode({ enableNetworkPolicy = "true" })
    "kube-proxy"             = null
    "eks-pod-identity-agent" = null
  }

  cluster_name         = aws_eks_cluster.telemetry.name
  addon_name           = each.key
  configuration_values = each.value
}

resource "aws_eks_addon" "coredns" {
  cluster_name = aws_eks_cluster.telemetry.name
  addon_name   = "coredns"

  depends_on = [aws_eks_node_group.default]
}

resource "aws_launch_template" "node" {
  name = "telemetry-eks-node"

  block_device_mappings {
    device_name = "/dev/xvda"

    ebs {
      volume_type           = "gp3"
      volume_size           = 20
      delete_on_termination = true
    }
  }

  # One hop keeps IMDS, and so the node role, out of reach of pods; they use their own pod roles.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  # default_tags tag the template only; these tag what it launches, so the cleanup check finds nodes,
  # volumes and ENIs by Project.
  dynamic "tag_specifications" {
    for_each = ["instance", "volume", "network-interface"]
    content {
      resource_type = tag_specifications.value
      tags          = { Project = "telemetry-monitor" }
    }
  }
}

# On-demand: the Free plan denies Spot.
resource "aws_eks_node_group" "default" {
  cluster_name    = aws_eks_cluster.telemetry.name
  node_group_name = "default"
  node_role_arn   = aws_iam_role.node.arn
  subnet_ids      = aws_subnet.public[*].id
  ami_type        = "AL2023_x86_64_STANDARD"
  instance_types  = [var.node_instance_type]

  launch_template {
    id      = aws_launch_template.node.id
    version = aws_launch_template.node.latest_version
  }

  scaling_config {
    desired_size = var.node_count
    min_size     = var.node_count
    max_size     = var.node_count
  }

  depends_on = [aws_iam_role_policy_attachment.node, aws_eks_addon.before_nodes]
}
