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

# Tripwires: the Free plan cannot bill, so these catch an accidental upgrade and guard the credits.
# zero-spend: leaves credits out, so it fires on the first cent of usage even when credits pay for it.
# one-dollar: nets credits off, so it fires only on real charges the credits do not cover.
# credit-burn: leaves credits out, so it fires once $15 of usage has been paid from credits; a forgotten
# EKS cluster costs about $6.8 a day, and a single run (terraform/eks) stays well under this.
resource "aws_budgets_budget" "tripwire" {
  for_each = {
    "zero-spend"  = { limit = "0.01", include_credit = false }
    "one-dollar"  = { limit = "1", include_credit = true }
    "credit-burn" = { limit = "15", include_credit = false }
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
