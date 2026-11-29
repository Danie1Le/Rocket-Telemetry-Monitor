# force_delete lets destroy remove the repositories with the pushed images still in them.
resource "aws_ecr_repository" "service" {
  for_each = toset(["simulator", "ingest", "processor"])

  name                 = "telemetry/${each.key}"
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = false
  }
}
