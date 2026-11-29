terraform {
  required_version = "~> 1.17.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = "us-east-2"

  default_tags {
    tags = {
      Project = "telemetry-monitor"
    }
  }
}

variable "alert_email" {
  description = "Address that receives the budget alerts."
  type        = string
}

# Tripwires only: the Free plan cannot bill, so these catch an accidental upgrade.
# zero-spend leaves credits out, so it fires on the first cent of usage even when credits pay for it.
# one-dollar nets credits off, so it fires only on charges the credits do not cover; usage paid from
# credits, such as a day on EKS (terraform/eks), does not trip it.
resource "aws_budgets_budget" "tripwire" {
  for_each = {
    "zero-spend" = { limit = "0.01", include_credit = false }
    "one-dollar" = { limit = "1", include_credit = true }
  }

  name         = "telemetry-monitor-${each.key}"
  budget_type  = "COST"
  time_unit    = "MONTHLY"
  limit_amount = each.value.limit
  limit_unit   = "USD"

  # Refunds and discounts net against spend and would hide the first charge.
  cost_types {
    include_credit   = each.value.include_credit
    include_refund   = false
    include_discount = false
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }
}
