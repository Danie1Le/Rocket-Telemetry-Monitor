output "readings_queue_url" {
  value = aws_sqs_queue.readings.url
}

output "dlq_url" {
  value = aws_sqs_queue.dlq.url
}

output "alerts_topic_arn" {
  value = aws_sns_topic.topic["alerts"].arn
}

output "demo_user_name" {
  value = aws_iam_user.demo.name
}

# Read by terraform/eks for the pod role policies.
output "readings_queue_arn" {
  value = aws_sqs_queue.readings.arn
}

output "dlq_arn" {
  value = aws_sqs_queue.dlq.arn
}

output "readings_table_arn" {
  value = aws_dynamodb_table.readings.arn
}

output "alerts_table_arn" {
  value = aws_dynamodb_table.alerts.arn
}
