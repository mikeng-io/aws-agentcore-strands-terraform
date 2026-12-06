output "ecr_repository_url" {
  value = aws_ecr_repository.study.repository_url
}

output "ecr_repository_name" {
  value = aws_ecr_repository.study.name
}

output "execution_role_arn" {
  value = aws_iam_role.execution.arn
}

output "execution_role_name" {
  value = aws_iam_role.execution.name
}
