provider "aws" {
  region = var.region

  default_tags {
    tags = {
      experiment-run-id = var.run_id
      experiment-ttl    = var.ttl
      experiment-slug   = var.slug
      project           = var.slug
      managed-by        = "terraform"
    }
  }
}
