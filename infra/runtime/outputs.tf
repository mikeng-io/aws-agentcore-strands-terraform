output "deployments" {
  value = {
    for platform, runtime in aws_bedrockagentcore_agent_runtime.study : platform => {
      runtime_id   = runtime.agent_runtime_id
      runtime_arn  = runtime.agent_runtime_arn
      version      = runtime.agent_runtime_version
      endpoint     = aws_bedrockagentcore_agent_runtime_endpoint.study[platform].name
      endpoint_arn = aws_bedrockagentcore_agent_runtime_endpoint.study[platform].agent_runtime_endpoint_arn
    }
  }
}
