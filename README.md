# One container on AgentCore Runtime V1 and V2

The same ARM64 image runs behind two IAM-authenticated endpoints in us-east-1. The probe checks whether the first call in a fresh session takes longer than its immediate repeat. A separate V2 invocation checks whether Nova Micro requests a local inventory lookup, receives its result, and returns that value.

## Architecture

~~~mermaid
flowchart LR
    Base["Terraform stage 1"] --> ECR["Private ECR"]
    Base --> IAM["Execution role"]
    Build["ARM64 build and offline HTTP smoke test"] --> ECR
    ECR --> V1["Runtime V1 / Study"]
    ECR --> V2["Runtime V2 / Study"]
    IAM --> V1
    IAM --> V2
    Runtime["Terraform stage 2"] --> V1
    Runtime --> V2
    Runner["Signed study runner"] --> V1
    Runner --> V2
    V1 --> Logs["CloudWatch"]
    V2 --> Logs
    V2 --> Nova["Nova Micro live probe"]
~~~

## Prerequisites

- Python 3.12, uv, GNU Make, Terraform 1.6+, AWS CLI v2 and Docker with an ARM64-capable Buildx builder.
- A dedicated AWS sandbox with short-lived credentials and an approved cost and time budget. Price both Terraform roots before the first apply. The builder needs approved access to the Python package index and the base image registries, or equivalent preloaded artifacts.
- A deployer with permission to create, read, tag and destroy the study resources and pass the exact execution role to AgentCore. The caller needs `bedrock-agentcore:InvokeAgentRuntime` on both runtime and named endpoint ARNs. The receipt runner also needs IAM and ECR reads, AgentCore control-plane reads, and CloudWatch log inspection and deletion on the run's groups.
- A fresh checkout or directory for each run. Keep its Terraform state, saved plans and `.study/` intact through teardown.

## Reproduce

Run the cloud steps from the isolated environment. Set `RUN_ID` to a unique lowercase run identifier, `TTL` to an RFC 3339 expiry, and `SHOWCASE_COMMIT` to the full Git commit for the source being built. The Makefile also accepts the run ID and expiry supplied to Terraform by the sandbox. Use the time remaining before the measurement cutoff for `MEASUREMENT_SECONDS`.

~~~sh
make setup lint test
make init
make plan-base
~~~

After account and cost preflight passes for the complete deployment:

~~~sh
make apply-base
make build-push
make plan-runtime
make apply-runtime
make run
~~~

The build target smoke-tests `/ping` and `/invocations` over loopback with the container network disabled. It pushes one run-specific immutable tag and records its ECR digest. Both runtimes receive that same tag. The runtime receipt checks the digest again, reads the selected version of each runtime, and checks each endpoint's live version.

The runner attempts five sequential pairs per platform, alternating platform order. Each first call has a new session ID. Its repeat uses the same session ID, and both calls use new client connections. The clock covers the signed invocation through the complete response body. An execution marker must match within a pair and differ across fresh sessions. Each probe has a 30-second deadline. The live request has a 60-second deadline and allows at most three non-streaming Converse calls with 128 output tokens per call.

## Results

A run writes five JSON files to `results/` by default. Set `OUTPUT` to choose another directory.

| File | Evidence |
| --- | --- |
| `native-terraform-inventory-and-iam.json` | Managed plan and state addresses, AWS-created endpoints, runtime and version readbacks, IAM scope, immutable release digest |
| `ecr-container-boot-and-cloudwatch.json` | One probe and its matching CloudWatch event per platform |
| `paired-runtime-invocation-latency.json` | Individual calls, valid pair counts, median first and repeat times, paired deltas |
| `nova-strands-tool-round-trip.json` | Model request IDs, tool arguments and result, token usage, or the original AWS error |
| `teardown-resource-absence.json` | Direct API absence checks and Terraform state addresses after cleanup |

Latency is inconclusive for a platform with fewer than five valid pairs. A daily-token throttle leaves the tool round trip unverified.

### Verified Run Summary (`us-east-1`, 2026-12-06)

Image digest: `sha256:27b64baf66b183c1d27ca09cd7e929d7b2c527ff8a92ca18b41049d50bbd80ad` · AWS provider `6.68.0` · `strands-agents` `1.69.0` · 10/10 valid paired trials:

| Metric | AgentCore V1 | AgentCore V2 | V2 − V1 |
| --- | ---: | ---: | ---: |
| Terraform deploy time (Runtime + Endpoint) | 27 s (24 s + 3 s) | 6 m 58 s (3 m 35 s + 3 m 23 s) | +6 m 31 s (15.5×) |
| Fresh-session first call median (`n=5`) | 930.0 ms | 2,107.0 ms | +1,176.9 ms (2.27×) |
| Same-session repeat median (`n=5`) | 626.0 ms | 750.5 ms | +124.6 ms |
| Paired cold-start delta median (`n=5`) | +327.9 ms | +1,433.9 ms | +1,106.1 ms |

- **CloudWatch log groups:** both runtimes auto-created `/aws/bedrock-agentcore/runtimes/...` log groups outside Terraform state (`V1` stream format `YYYY/MM/DD/[runtime-logs]<uuid>`; `V2` stream format `runtime-logs-<session-id>`).
- **Live Nova Micro probe:** IAM execution role reached `bedrock-runtime:Converse` on `amazon.nova-micro-v1:0` with zero authorization errors and recorded the new-account `429 ThrottlingException: Too many tokens per day` receipt.
- **Teardown:** V2 endpoint deleted in 3 m 22 s; V1 endpoint exceeded Terraform's 5 m default delete timeout (~8 m total while draining), then both runtimes, ECR, IAM, and auto-created log groups verified absent (`residual_count: 0`).

## Teardown

Run `make destroy` after measurement or a partial apply. It records runtime identities, destroys the runtime stage before the base stage, removes exact run-owned log groups after runtime deletion, and checks service APIs for residual resources. Allow time for AWS deletion before the final verification. Keep a failed teardown and its receipts for reconciliation. If startup fails before measurement, run `uv run agentcore-study diagnose` in the same environment to capture runtime status and available V2 build logs.

The published receipts omit account IDs, credentials and local paths. Treat Terraform state, plans and `.study/` as private. Review receipt contents before sharing them.
