data "aws_region" "current" {}

output "cluster_name" {
  value = aws_eks_cluster.telemetry.name
}

output "region" {
  value = data.aws_region.current.region
}

output "ecr_repository_urls" {
  value = { for service, repo in aws_ecr_repository.service : service => repo.repository_url }
}

output "ingest_role_arn" {
  value = aws_iam_role.pod["ingest"].arn
}

output "processor_role_arn" {
  value = aws_iam_role.pod["processor"].arn
}

output "update_kubeconfig_command" {
  value = "aws eks update-kubeconfig --region ${data.aws_region.current.region} --name ${aws_eks_cluster.telemetry.name} --alias eks-telemetry"
}
