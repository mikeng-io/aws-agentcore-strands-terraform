import json
import re
import subprocess
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from .config import ENDPOINT, MODEL_ID, PLATFORMS, REGION, Deployment, Snapshot
from .runner import pages, utc_now
from .server import aws_error

LOG_PREFIX = "/aws/bedrock-agentcore/runtimes/"
NOT_FOUND = {
    "ResourceNotFoundException",
    "RepositoryNotFoundException",
    "ImageNotFoundException",
    "NoSuchEntity",
    "NoSuchEntityException",
}


def tf(root: Path, stage: str, *command: str) -> str:
    result = subprocess.run(
        ["terraform", f"-chdir={root / 'infra' / stage}", *command],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode:
        if command == ("state", "list") and "No state file was found" in result.stderr:
            return ""
        raise RuntimeError(f"Terraform {stage} {command[0]} failed with exit {result.returncode}")
    return result.stdout


def terraform_outputs(root: Path, stage: str) -> dict:
    return {
        name: item["value"] for name, item in json.loads(tf(root, stage, "output", "-json")).items()
    }


def state_addresses(root: Path) -> dict:
    return {stage: tf(root, stage, "state", "list").splitlines() for stage in ("base", "runtime")}


def plan_addresses(root: Path) -> dict:
    return {
        stage: [
            {"address": item["address"], "actions": item["change"]["actions"]}
            for item in json.loads(tf(root, stage, "show", "-json", "create.tfplan"))[
                "resource_changes"
            ]
            if item["mode"] == "managed"
        ]
        for stage in ("base", "runtime")
    }


def cloud_read(method, **kwargs) -> dict:
    try:
        response = method(**kwargs)
        return {
            "status": "present",
            "value": {key: value for key, value in response.items() if key != "ResponseMetadata"},
        }
    except ClientError as error:
        receipt = aws_error(error)
        state = "absent" if receipt["code"] in NOT_FOUND else "unknown"
        return {"status": state, "aws_error": receipt}
    except BotoCoreError as error:
        return {"status": "unknown", "error": type(error).__name__}


def exact_log_groups(logs, snapshot: Snapshot) -> list[dict]:
    groups = []
    for runtime_id, endpoints in snapshot.runtimes.items():
        for group in pages(
            logs.describe_log_groups, "logGroups", logGroupNamePrefix=f"{LOG_PREFIX}{runtime_id}-"
        ):
            if group["logGroupName"] in {f"{LOG_PREFIX}{runtime_id}-{name}" for name in endpoints}:
                groups.append(group)
    return groups


def discover(control, snapshot: Snapshot) -> None:
    for runtime in pages(control.list_agent_runtimes, "agentRuntimes"):
        if runtime["agentRuntimeName"] in snapshot.runtime_names:
            runtime_id = runtime["agentRuntimeId"]
            if not runtime_id.startswith(f"{runtime['agentRuntimeName']}-"):
                raise ValueError("Unexpected runtime ID for run-owned name")
            snapshot.runtimes.setdefault(runtime_id, {"DEFAULT", ENDPOINT})
    for runtime_id, names in snapshot.runtimes.items():
        try:
            names.update(
                endpoint["name"]
                for endpoint in pages(
                    control.list_agent_runtime_endpoints,
                    "runtimeEndpoints",
                    agentRuntimeId=runtime_id,
                )
            )
        except control.exceptions.ResourceNotFoundException:
            continue


def capture_snapshot(control, snapshot: Snapshot, root: Path) -> None:
    discover(control, snapshot)
    outputs = terraform_outputs(root, "runtime")
    for deployment in outputs.get("deployments", {}).values():
        snapshot.runtimes.setdefault(deployment["runtime_id"], {"DEFAULT", deployment["endpoint"]})
    for runtime_id in snapshot.runtimes:
        current = cloud_read(control.get_agent_runtime, agentRuntimeId=runtime_id)
        if current["status"] == "unknown":
            raise RuntimeError(f"Could not capture runtime {runtime_id}")
        details = current.get("value", {}).get("workloadIdentityDetails", {})
        if arn := details.get("workloadIdentityArn"):
            snapshot.workloads.add(arn.rsplit("/", 1)[-1])


def runtime_arns(snapshot: Snapshot) -> list[str]:
    prefix = f"arn:aws:bedrock-agentcore:{REGION}:{snapshot.account}:runtime"
    return [
        arn
        for runtime, endpoints in snapshot.runtimes.items()
        for arn in [
            f"{prefix}/{runtime}",
            *(f"{prefix}/{runtime}/runtime-endpoint/{name}" for name in endpoints),
        ]
    ]


def log_deliveries(logs, snapshot: Snapshot) -> list[dict]:
    return [
        source
        for arn in runtime_arns(snapshot)
        for source in pages(logs.describe_delivery_sources, "deliverySources", resourceArns=[arn])
    ]


def verify_absence(clients: dict, snapshot: Snapshot) -> dict:
    ecr, iam, control, logs = (
        clients[name] for name in ("ecr", "iam", "bedrock-agentcore-control", "logs")
    )
    checks = {
        "repository": cloud_read(ecr.describe_repositories, repositoryNames=[snapshot.name]),
        "image": cloud_read(
            ecr.describe_images,
            repositoryName=snapshot.name,
            imageIds=[{"imageTag": snapshot.name}],
        ),
        "role": cloud_read(iam.get_role, RoleName=snapshot.name),
        "policy": cloud_read(
            iam.get_role_policy, RoleName=snapshot.name, PolicyName="runtime-execution"
        ),
    }
    for runtime_id, endpoints in snapshot.runtimes.items():
        by_runtime = {"agentRuntimeId": runtime_id}
        checks[runtime_id] = cloud_read(control.get_agent_runtime, **by_runtime)
        for endpoint in sorted(endpoints):
            checks[f"{runtime_id}/{endpoint}"] = cloud_read(
                control.get_agent_runtime_endpoint, **by_runtime, endpointName=endpoint
            )
    for name in sorted(snapshot.workloads):
        checks[f"workload_identity/{name}"] = cloud_read(control.get_workload_identity, name=name)
    # Report exact identities and service errors. A list failure is indeterminate.
    for name, read in (
        ("log_groups", lambda: exact_log_groups(logs, snapshot)),
        ("log_delivery_sources", lambda: log_deliveries(logs, snapshot)),
    ):
        try:
            resources = read()
            checks[name] = {"status": "present" if resources else "absent", "value": resources}
        except ClientError as error:
            checks[name] = {"status": "unknown", "aws_error": aws_error(error)}
        except BotoCoreError as error:
            checks[name] = {"status": "unknown", "error": type(error).__name__}
    return checks


def cleanup_logs(logs, snapshot: Snapshot) -> list[dict]:
    removed = []
    for group in exact_log_groups(logs, snapshot):
        name = group["logGroupName"]
        logs.delete_log_group(logGroupName=name)
        removed.append({"group": name, "delete_requested_at": utc_now()})
    return removed


def expected_permissions(
    snapshot: Snapshot, role_arn: str, deployments: dict[str, Deployment]
) -> dict:
    return {
        "deployer": {
            "action": "iam:PassRole",
            "resource": role_arn,
            "iam:PassedToService": "bedrock-agentcore.amazonaws.com",
        },
        "caller": {
            "action": "bedrock-agentcore:InvokeAgentRuntime",
            "resources": [
                arn for d in deployments.values() for arn in (d.runtime_arn, d.endpoint_arn)
            ],
            "qualifiers": [d.endpoint for d in deployments.values()],
        },
        "evaluation": "Required scope. Effective identity policy, session policy and SCP are separate.",
        "source_account": snapshot.account,
    }


def iam_matches(snapshot: Snapshot, trust: dict, policy: dict, repository_arn: str) -> bool:
    def items(value: str | list[str]) -> set[str]:
        return {value} if isinstance(value, str) else set(value)

    trusted = trust["Statement"]
    if len(trusted) != 1:
        return False
    service = "bedrock-agentcore.amazonaws.com"
    statement = trusted[0]
    condition = statement.get("Condition", {})
    source_arn = f"arn:aws:bedrock-agentcore:{REGION}:{snapshot.account}:runtime"
    if (
        statement.get("Effect") != "Allow"
        or items(statement.get("Action", [])) != {"sts:AssumeRole"}
        or statement.get("Principal") != {"Service": service}
        or condition.get("StringEquals") != {"aws:SourceAccount": snapshot.account}
        or items(condition.get("ArnLike", {}).get("aws:SourceArn", []))
        != {f"{source_arn}/{name}-*" for name in snapshot.runtime_names}
    ):
        return False

    scoped = {}
    for grant in policy["Statement"]:
        if grant["Effect"] != "Allow" or set(grant) - {"Sid", "Effect", "Action", "Resource"}:
            return False
        for action in items(grant["Action"]):
            scoped.setdefault(action, set()).update(items(grant["Resource"]))
    log_group = f"arn:aws:logs:{REGION}:{snapshot.account}:log-group:/aws/bedrock-agentcore/*"
    foundation_model = f"arn:aws:bedrock:{REGION}::foundation-model/{MODEL_ID}"
    return scoped == {
        "ecr:GetAuthorizationToken": {"*"},
        "ecr:BatchCheckLayerAvailability": {repository_arn},
        "ecr:BatchGetImage": {repository_arn},
        "ecr:GetDownloadUrlForLayer": {repository_arn},
        "logs:CreateLogGroup": {log_group},
        "logs:DescribeLogStreams": {log_group},
        "logs:CreateLogStream": {f"{log_group}:log-stream:*"},
        "logs:PutLogEvents": {f"{log_group}:log-stream:*"},
        "bedrock:InvokeModel": {foundation_model},
        "bedrock:InvokeModelWithResponseStream": {foundation_model},
    }


def inventory(clients: dict, snapshot: Snapshot, root: Path, build: str) -> tuple[dict, dict]:
    ecr, iam, control = (clients[name] for name in ("ecr", "iam", "bedrock-agentcore-control"))
    base = terraform_outputs(root, "base")
    runtime = terraform_outputs(root, "runtime")
    deployments = {
        key: Deployment.model_validate(value) for key, value in runtime["deployments"].items()
    }
    expected_uri = f"{base['ecr_repository_url']}:{snapshot.name}"
    repo = ecr.describe_repositories(repositoryNames=[snapshot.name])["repositories"][0]
    image = ecr.describe_images(
        repositoryName=snapshot.name, imageIds=[{"imageTag": snapshot.name}]
    )["imageDetails"][0]
    role = iam.get_role(RoleName=snapshot.name)["Role"]
    role_policy = iam.get_role_policy(RoleName=snapshot.name, PolicyName="runtime-execution")[
        "PolicyDocument"
    ]
    iam_verified = iam_matches(
        snapshot, role["AssumeRolePolicyDocument"], role_policy, repo["repositoryArn"]
    )
    attached_policies = list(
        pages(
            iam.list_attached_role_policies,
            "AttachedPolicies",
            "Marker",
            RoleName=snapshot.name,
        )
    )
    inline_policies = list(
        pages(
            iam.list_role_policies,
            "PolicyNames",
            "Marker",
            RoleName=snapshot.name,
        )
    )
    iam_verified &= not attached_policies and inline_policies == ["runtime-execution"]
    runtime_readbacks = {}
    valid = (
        iam_verified
        and set(deployments) == set(PLATFORMS)
        and repo["imageTagMutability"] == "IMMUTABLE"
        and repo["repositoryUri"] == base["ecr_repository_url"]
        and re.fullmatch(r"sha256:[0-9a-f]{64}", image["imageDigest"]) is not None
        and role["Arn"] == base["execution_role_arn"]
        and {"Key": "experiment-run-id", "Value": snapshot.run_id} in role.get("Tags", [])
    )
    for platform, deployment in deployments.items():
        params = {"agentRuntimeId": deployment.runtime_id}
        observed = control.get_agent_runtime(**params, agentRuntimeVersion=deployment.version)
        named = control.get_agent_runtime_endpoint(**params, endpointName=deployment.endpoint)
        default = control.get_agent_runtime_endpoint(**params, endpointName="DEFAULT")
        for resource in (observed, named, default):
            resource.pop("ResponseMetadata", None)
        versions = list(pages(control.list_agent_runtime_versions, "agentRuntimes", **params))
        valid &= (
            observed["agentRuntimeArn"] == deployment.runtime_arn
            and observed["agentRuntimeVersion"] == deployment.version
            and observed["status"] == "READY"
            and observed.get("platformVersion") == platform
            and observed["roleArn"] == role["Arn"]
            and observed["networkConfiguration"]["networkMode"] == "PUBLIC"
            and observed["protocolConfiguration"]["serverProtocol"] == "HTTP"
            and not observed.get("authorizerConfiguration")
            and observed["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"]
            == expected_uri
            and observed.get("lifecycleConfiguration")
            == {"idleRuntimeSessionTimeout": 60, "maxLifetime": 180}
            and observed.get("environmentVariables", {}).get("PLATFORM_LABEL") == platform
            and named["name"] == deployment.endpoint
            and named["agentRuntimeEndpointArn"] == deployment.endpoint_arn
            and named["liveVersion"]
            == named.get("targetVersion", named["liveVersion"])
            == deployment.version
            and named["status"] == default["status"] == "READY"
            and default["liveVersion"] == deployment.version
            and any(item["agentRuntimeVersion"] == deployment.version for item in versions)
        )
        runtime_readbacks[platform] = {
            "terraform_managed": {
                "runtime": {
                    key: observed.get(key)
                    for key in (
                        "agentRuntimeArn",
                        "agentRuntimeId",
                        "agentRuntimeVersion",
                        "status",
                        "platformVersion",
                        "lifecycleConfiguration",
                        "agentRuntimeArtifact",
                        "roleArn",
                        "protocolConfiguration",
                        "networkConfiguration",
                        "authorizerConfiguration",
                    )
                },
                "named_endpoint": named,
            },
            "aws_created": {
                "default_endpoint": default,
                "versions": versions,
                "workload_identity": observed.get("workloadIdentityDetails"),
            },
        }
    plans = plan_addresses(root)
    state = state_addresses(root)
    managed_state = {
        stage: sorted(address for address in addresses if not address.startswith("data."))
        for stage, addresses in state.items()
    }
    planned = {
        stage: sorted(item["address"] for item in items if item["actions"] != ["delete"])
        for stage, items in plans.items()
    }
    valid &= managed_state == planned and all(
        len(items) == count
        for items, count in ((managed_state["base"], 3), (managed_state["runtime"], 4))
    )
    return {
        "verified": valid,
        "plan": plans,
        "state_addresses": state,
        "counts": {
            "planned": {key: len(value) for key, value in planned.items()},
            "applied": {key: len(value) for key, value in managed_state.items()},
            "observed": {
                "repositories": 1,
                "images": 1,
                "execution_roles": 1,
                "inline_policies": 1,
                "runtimes": len(runtime_readbacks),
                "named_endpoints": len(runtime_readbacks),
                "default_endpoints": len(runtime_readbacks),
            },
        },
        "repository": repo,
        "image": image,
        "runtimes": runtime_readbacks,
        "execution_role": {
            "arn": role["Arn"],
            "trust": role["AssumeRolePolicyDocument"],
            "inline_policy": role_policy,
        },
        "permissions": expected_permissions(snapshot, role["Arn"], deployments),
        "iam_scope_verified": iam_verified,
        "caller_identity": clients["sts"].get_caller_identity()["Arn"],
        "image_digest": image["imageDigest"],
        "build_id": build,
    }, deployments
