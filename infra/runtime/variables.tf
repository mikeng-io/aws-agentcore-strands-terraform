variable "region" {
  type    = string
  default = "us-east-1"

  validation {
    condition     = var.region == "us-east-1"
    error_message = "This study pins the Runtime and Nova Micro to us-east-1."
  }
}

variable "run_id" {
  type = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{2,30}$", var.run_id))
    error_message = "Use 3–31 lowercase letters, digits, or hyphens, starting with a letter or digit."
  }
}

variable "ttl" {
  type = string

  validation {
    condition     = can(formatdate("YYYY", var.ttl))
    error_message = "Supply the expiration in RFC 3339 format."
  }
}

variable "slug" {
  type    = string
  default = "agentcore-strands-terraform"
}

variable "image_uri" {
  type = string

  validation {
    condition     = can(regex("^[0-9]{12}\\.dkr\\.ecr\\.us-east-1\\.amazonaws\\.com/[a-z0-9/_-]+:study-[a-z0-9-]+$", var.image_uri))
    error_message = "Use the run-specific immutable tag in the private us-east-1 ECR repository."
  }
}

variable "execution_role_arn" {
  type = string
}
