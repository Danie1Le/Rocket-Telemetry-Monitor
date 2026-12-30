resource "aws_iam_role" "cluster" {
  name = "telemetry-eks-cluster"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
    }]
  })
}

resource "aws_iam_role_policy_attachment" "cluster" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_iam_role" "node" {
  name = "telemetry-eks-node"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# vpc-cni runs on the host network and uses the node role for ENIs; the launch template keeps pods off it.
resource "aws_iam_role_policy_attachment" "node" {
  for_each = toset([
    "AmazonEKSWorkerNodePolicy",
    "AmazonEKS_CNI_Policy",
    "AmazonEC2ContainerRegistryPullOnly",
  ])

  role       = aws_iam_role.node.name
  policy_arn = "arn:aws:iam::aws:policy/${each.key}"
}

# Pod roles use EKS Pod Identity, not IRSA: IRSA needs an IAM OIDC provider, and the Free Tier SCP
# for projects denies "iam:*Provider*". Each role is limited by session tags to one service account
# in this cluster, and the association below is what hands it to that service account. Leave the
# eks.amazonaws.com/role-arn annotation off the service accounts: it makes EKS inject IRSA credentials,
# which the SDKs try before Pod Identity and which fail without the OIDC provider.
locals {
  pod_roles = {
    ingest    = { namespace = "telemetry", service_account = "ingest", policy = data.aws_iam_policy_document.ingest.json }
    processor = { namespace = "telemetry", service_account = "processor", policy = data.aws_iam_policy_document.processor.json }
    # KEDA reads the queue depth with its own identity (TriggerAuthentication identityOwner: keda):
    # with Pod Identity there is no IRSA annotation for identityOwner: workload to find.
    keda = { namespace = "keda", service_account = "keda-operator", policy = data.aws_iam_policy_document.keda.json }
  }
}

data "aws_iam_policy_document" "pod_trust" {
  for_each = local.pod_roles

  statement {
    actions = ["sts:AssumeRole", "sts:TagSession"]

    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/eks-cluster-arn"
      values   = [aws_eks_cluster.telemetry.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/kubernetes-namespace"
      values   = [each.value.namespace]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/kubernetes-service-account"
      values   = [each.value.service_account]
    }
  }
}

resource "aws_iam_role" "pod" {
  for_each = local.pod_roles

  name               = "telemetry-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.pod_trust[each.key].json
}

resource "aws_iam_role_policy" "pod" {
  for_each = local.pod_roles

  name   = "telemetry-${each.key}"
  role   = aws_iam_role.pod[each.key].id
  policy = each.value.policy
}

resource "aws_eks_pod_identity_association" "pod" {
  for_each = local.pod_roles

  cluster_name    = aws_eks_cluster.telemetry.name
  namespace       = each.value.namespace
  service_account = each.value.service_account
  role_arn        = aws_iam_role.pod[each.key].arn
}

# The scoping in terraform/main/iam.tf, split by service.
data "aws_iam_policy_document" "ingest" {
  statement {
    actions   = ["sqs:SendMessage"]
    resources = [local.main.readings_queue_arn]
  }

  statement {
    actions   = ["dynamodb:Query"]
    resources = [local.main.alerts_table_arn]
  }
}

data "aws_iam_policy_document" "processor" {
  statement {
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [local.main.readings_queue_arn]
  }

  statement {
    actions   = ["sqs:SendMessage", "sqs:GetQueueAttributes"]
    resources = [local.main.dlq_arn]
  }

  statement {
    actions   = ["dynamodb:BatchWriteItem"]
    resources = [local.main.readings_table_arn]
  }

  statement {
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"]
    resources = [local.main.alerts_table_arn]
  }

  statement {
    actions   = ["sns:Publish"]
    resources = [local.main.alerts_topic_arn]
  }
}

data "aws_iam_policy_document" "keda" {
  statement {
    actions   = ["sqs:GetQueueAttributes"]
    resources = [local.main.readings_queue_arn]
  }
}
