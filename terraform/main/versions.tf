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
  description = "Address that receives Alert and ops emails."
  type        = string
}

# PAY_PER_REQUEST is for the EKS run (terraform/eks), so the full-rate load is not capped at 20 WCU.
variable "dynamodb_billing_mode" {
  description = "PROVISIONED (the always-free capacities in dynamodb.tf) or PAY_PER_REQUEST."
  type        = string
  default     = "PROVISIONED"

  validation {
    condition     = contains(["PROVISIONED", "PAY_PER_REQUEST"], var.dynamodb_billing_mode)
    error_message = "dynamodb_billing_mode must be PROVISIONED or PAY_PER_REQUEST."
  }
}
