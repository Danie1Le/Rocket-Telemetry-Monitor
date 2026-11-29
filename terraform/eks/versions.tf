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

# Free Tier eligible x86 types only (the images are built for amd64). t3.small has 2 GiB and
# 11 pods per node, which the stack at 5 processor replicas nearly fills; c7i-flex.large has
# 4 GiB and 29 pods per node.
variable "node_instance_type" {
  description = "EC2 instance type of the managed node group."
  type        = string
  default     = "c7i-flex.large"
}

variable "node_count" {
  description = "Number of nodes. Fixed: there is no cluster autoscaler."
  type        = number
  default     = 2
}
