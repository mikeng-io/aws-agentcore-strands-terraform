locals {
  platforms = toset(["V1", "V2"])
  prefix    = "study_${replace(var.run_id, "-", "_")}"
}

resource "aws_bedrockagentcore_agent_runtime" "study" {
  for_each = local.platforms

  agent_runtime_name = "${local.prefix}_${lower(each.key)}"
  role_arn           = var.execution_role_arn
  platform_version   = each.key

  environment_variables = {
    PLATFORM_LABEL = each.key
  }

  agent_runtime_artifact {
    container_configuration {
      container_uri = var.image_uri
    }
  }

  network_configuration {
    network_mode = "PUBLIC"
  }

  protocol_configuration {
    server_protocol = "HTTP"
  }

  lifecycle_configuration = [{
    idle_runtime_session_timeout = 60
    max_lifetime                 = 180
  }]

  timeouts {
    create = "18m"
    delete = "8m"
  }
}

resource "aws_bedrockagentcore_agent_runtime_endpoint" "study" {
  for_each = aws_bedrockagentcore_agent_runtime.study

  name                  = "Study"
  agent_runtime_id      = each.value.agent_runtime_id
  agent_runtime_version = each.value.agent_runtime_version

  timeouts {
    create = "5m"
    delete = "5m"
  }
}
