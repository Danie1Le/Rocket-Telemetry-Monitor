locals {
  provisioned = var.dynamodb_billing_mode == "PROVISIONED"
}

# By default provisioned with no auto scaling: 25 RCU/WCU is the always-free ceiling across both tables.
resource "aws_dynamodb_table" "readings" {
  name           = "readings"
  billing_mode   = var.dynamodb_billing_mode
  read_capacity  = local.provisioned ? 20 : null
  write_capacity = local.provisioned ? 20 : null
  hash_key       = "flightSensor"
  range_key      = "second"

  attribute {
    name = "flightSensor"
    type = "S"
  }

  attribute {
    name = "second"
    type = "N"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
}

resource "aws_dynamodb_table" "alerts" {
  name           = "alerts"
  billing_mode   = var.dynamodb_billing_mode
  read_capacity  = local.provisioned ? 5 : null
  write_capacity = local.provisioned ? 5 : null
  hash_key       = "flightId"
  range_key      = "alertKey"

  attribute {
    name = "flightId"
    type = "S"
  }

  attribute {
    name = "alertKey"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
}
