.DEFAULT_GOAL := test
SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.NOTPARALLEL:
.PHONY: setup lint test init plan-base apply-base build-push plan-runtime apply-runtime run inventory destroy

REGION := us-east-1
RUN_ID ?= $(TF_VAR_experiment_run_id)
TTL ?= $(TF_VAR_experiment_ttl)
SLUG := agentcore-strands-terraform
BUILD_ID ?= study-$(RUN_ID)
OUTPUT ?= results
MEASUREMENT_SECONDS ?= 540

export RUN_ID BUILD_ID SHOWCASE_COMMIT
export TF_VAR_run_id = $(RUN_ID)
export TF_VAR_ttl = $(TTL)
export TF_VAR_slug = $(SLUG)
export TF_VAR_region = $(REGION)
export TF_IN_AUTOMATION = 1
export TF_INPUT = 0

STUDY = uv run --locked agentcore-study --output "$(OUTPUT)"
BASE = terraform -chdir=infra/base
RUNTIME = terraform -chdir=infra/runtime

setup:
	uv sync --locked --python 3.12

lint:
	uv run --locked ruff check
	uv run --locked ruff format --check

test:
	AWS_EC2_METADATA_DISABLED=true uv run --locked pytest

init:
	$(BASE) init -lockfile=readonly
	$(RUNTIME) init -lockfile=readonly
	terraform fmt -check -recursive infra
	$(BASE) validate
	$(RUNTIME) validate

plan-base:
	$(BASE) plan -out=create.tfplan

apply-base:
	$(STUDY) baseline
	$(BASE) apply create.tfplan

build-push:
	@repo="$$( $(BASE) output -raw ecr_repository_url )"; \
	role="$$( $(BASE) output -raw execution_role_arn )"; \
	tag="study-$$RUN_ID"; \
	image="$$repo:$$tag"; \
	local_image="$(SLUG):$$tag"; \
	docker buildx build --platform linux/arm64 --load --provenance=false \
	  --build-arg "BUILD_ID=$$BUILD_ID" -f docker/Dockerfile -t "$$local_image" .; \
	docker run --rm --network none --entrypoint /app/.venv/bin/python "$$local_image" \
	  -m agentcore_strands_terraform.smoke; \
	export DOCKER_CONFIG="$$(mktemp -d)"; \
	trap 'rm -rf "$$DOCKER_CONFIG"' EXIT; \
	registry="$$(printf '%s\n' "$$repo" | cut -d / -f 1)"; \
	aws ecr get-login-password --region "$(REGION)" | \
	  docker login --username AWS --password-stdin "$$registry"; \
	docker tag "$$local_image" "$$image"; \
	docker push "$$image"; \
	digest="$$(aws ecr describe-images --region "$(REGION)" \
	  --repository-name "$$tag" --image-ids "imageTag=$$tag" \
	  --query 'imageDetails[0].imageDigest' --output text)"; \
	[[ "$$digest" =~ ^sha256:[0-9a-f]{64}$$ ]]; \
	umask 077; \
	mkdir -p .study; \
	printf '%s\n' "$$digest" > .study/image-digest; \
	printf '{"image_uri":"%s","execution_role_arn":"%s"}\n' "$$image" "$$role" > \
	  infra/runtime/release.auto.tfvars.json

plan-runtime:
	$(RUNTIME) plan -out=create.tfplan

apply-runtime:
	$(RUNTIME) apply create.tfplan

inventory:
	$(STUDY) --expected-digest "$$(cat .study/image-digest)" inventory

run:
	$(STUDY) --measurement-seconds "$(MEASUREMENT_SECONDS)" \
	  --expected-digest "$$(cat .study/image-digest)" measure

destroy:
	@capture=0; runtime=0; base=0; logs=0; verify=0; \
	$(STUDY) capture || capture=$$?; \
	if [[ -f infra/runtime/terraform.tfstate ]]; then \
	  $(RUNTIME) destroy -auto-approve || runtime=$$?; \
	fi; \
	if [[ $$runtime -eq 0 && -f infra/base/terraform.tfstate ]]; then \
	  $(BASE) destroy -auto-approve || base=$$?; \
	fi; \
	$(STUDY) cleanup-logs || logs=$$?; \
	$(STUDY) verify-teardown || verify=$$?; \
	(( capture == 0 && runtime == 0 && base == 0 && logs == 0 && verify == 0 ))
