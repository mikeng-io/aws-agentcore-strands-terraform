import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from time import monotonic

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import ValidationError

from . import inventory as cloud
from .config import REGION, Snapshot, StudyConfig
from .runner import (
    FILENAMES,
    DeadlineExpired,
    boot_proofs,
    deadline,
    latency_trials,
    live_trial,
    metadata,
    paired_statistics,
    redact,
    utc_now,
    write_json,
)
from .server import aws_error


def client(service: str, *, read_timeout: int = 8):
    return boto3.client(
        service,
        region_name=REGION,
        config=Config(
            retries={"total_max_attempts": 1},
            connect_timeout=2,
            read_timeout=read_timeout,
        ),
    )


def receipt(config: StudyConfig, snapshot: Snapshot, name: str, body: dict) -> None:
    context = metadata(config.commit, config.build_id)
    write_json(
        config.output / FILENAMES[name],
        {**context, "run_id": snapshot.run_id, **body},
        account=snapshot.account,
    )


def capture(config: StudyConfig, clients: dict, snapshot: Snapshot) -> None:
    try:
        cloud.capture_snapshot(clients["bedrock-agentcore-control"], snapshot, config.root)
    finally:
        write_json(config.private / "resources.json", snapshot.model_dump(mode="json"))


def baseline(config: StudyConfig, clients: dict, snapshot: Snapshot) -> int:
    marker = config.private / "baseline.json"
    if marker.exists():
        verify_baseline(config, snapshot)
        return 0
    cloud.discover(clients["bedrock-agentcore-control"], snapshot)
    checks = cloud.verify_absence(clients, snapshot)
    if snapshot.runtimes or any(check["status"] != "absent" for check in checks.values()):
        raise RuntimeError("The run-specific baseline is occupied or could not be read")
    write_json(
        marker,
        {
            "utc": utc_now(),
            "run_id": snapshot.run_id,
            "account": snapshot.account,
            "checks": checks,
        },
    )
    return 0


def verify_baseline(config: StudyConfig, snapshot: Snapshot) -> dict:
    original = json.loads((config.private / "baseline.json").read_text())
    if (original["run_id"], original["account"]) != (snapshot.run_id, snapshot.account):
        raise RuntimeError("The run ID or AWS account differs from the recorded baseline")
    return original


def teardown(config: StudyConfig, clients: dict, snapshot: Snapshot) -> int:
    baseline_record = verify_baseline(config, snapshot)
    control = clients["bedrock-agentcore-control"]
    cloud.discover(control, snapshot)
    checks = cloud.verify_absence(clients, snapshot)
    states = cloud.state_addresses(config.root)
    before_destroy = (config.private / "before-destroy.json").is_file()
    verified = (
        before_destroy
        and not any(states.values())
        and all(check["status"] == "absent" for check in checks.values())
    )
    cleanup = config.private / "removed-logs.json"
    receipt(
        config,
        snapshot,
        "teardown",
        {
            "destroy_verified": verified,
            "checks": checks,
            "state_addresses": states,
            "counts": {
                "checked": len(checks),
                "absent": sum(check["status"] == "absent" for check in checks.values()),
            },
            "baseline_utc": baseline_record["utc"],
            "pre_destroy_capture": before_destroy,
            "removed_log_groups": json.loads(cleanup.read_text())["groups"]
            if cleanup.is_file()
            else [],
            "runtime_sessions": {
                "idle_timeout_seconds": 60,
                "max_lifetime_seconds": 180,
                "direct_session_readback": "unavailable",
            },
        },
    )
    return 0 if verified else 1


def measure(
    config: StudyConfig,
    clients: dict,
    snapshot: Snapshot,
    inv: dict,
    deployments: dict,
    cutoff: float,
) -> int:
    pairs = latency_trials(
        lambda: client("bedrock-agentcore", read_timeout=30),
        deployments,
        config.build_id,
        cutoff - 65,
    )
    shared = {
        "image_digest": inv["image_digest"],
        "deployments": {p: dep.model_dump() for p, dep in deployments.items()},
        "lifecycle": {
            p: inv["runtimes"][p]["terraform_managed"]["runtime"]["lifecycleConfiguration"]
            for p in deployments
        },
    }
    statistics = paired_statistics(pairs)
    receipt(config, snapshot, "latency", {**shared, "pairs": pairs, **statistics})
    live = live_trial(
        lambda: client("bedrock-agentcore", read_timeout=60),
        deployments["V2"],
        config.build_id,
        cutoff - 5,
    )
    receipt(config, snapshot, "live", {**shared, **live})
    proofs = boot_proofs(clients["logs"], deployments, pairs, cutoff)
    receipt(config, snapshot, "boot", {**shared, "proofs": proofs})
    inv["aws_created_log_groups"] = [
        {"group": proof["log"]["group"], "platform": platform}
        for platform, proof in proofs.items()
        if proof["verified_n"]
    ]
    receipt(config, snapshot, "inventory", inv)
    return 0 if all(proof["verified_n"] == 1 for proof in proofs.values()) else 1


def diagnose(config: StudyConfig, clients: dict, snapshot: Snapshot) -> int:
    checks = {}
    control = clients["bedrock-agentcore-control"]
    logs = clients["logs"]
    for runtime_id in snapshot.runtimes:
        runtime = cloud.cloud_read(control.get_agent_runtime, agentRuntimeId=runtime_id)
        group = f"{cloud.LOG_PREFIX}{runtime_id}-DEFAULT"
        streams = cloud.cloud_read(
            logs.describe_log_streams,
            logGroupName=group,
            logStreamNamePrefix="build-logs-",
            limit=10,
        )
        events = {
            item["logStreamName"]: cloud.cloud_read(
                logs.get_log_events,
                logGroupName=group,
                logStreamName=item["logStreamName"],
                limit=25,
            )
            for item in streams.get("value", {}).get("logStreams", [])
        }
        checks[runtime_id] = {
            "status": runtime.get("value", {}).get("status"),
            "failure_reason": runtime.get("value", {}).get("failureReason"),
            "aws_error": runtime.get("aws_error"),
            "build_log_group": group,
            "build_events": events,
        }
    receipt(config, snapshot, "boot", {"verified": False, "diagnostics": checks})
    return 0


def run(args: argparse.Namespace) -> int:
    start = monotonic()
    config = StudyConfig(
        Path.cwd(),
        args.output,
        Path(".study"),
        args.commit or "unpublished",
        args.build_id or f"study-{args.run_id}",
        args.measurement_seconds,
    )
    sts = client("sts")
    snapshot = Snapshot(run_id=args.run_id, account=sts.get_caller_identity()["Account"])
    if args.command == "measure" and (
        not args.expected_digest or not re.fullmatch(r"sha256:[0-9a-f]{64}", args.expected_digest)
    ):
        raise RuntimeError("Pass the SHA-256 digest recorded after pushing the immutable tag")
    clients = {
        service: client(service) for service in ("ecr", "iam", "bedrock-agentcore-control", "logs")
    }
    clients["sts"] = sts
    if args.command == "baseline":
        return baseline(config, clients, snapshot)
    verify_baseline(config, snapshot)
    saved = config.private / "resources.json"
    if saved.is_file():
        previous = Snapshot.model_validate_json(saved.read_text())
        if (previous.run_id, previous.account) != (snapshot.run_id, snapshot.account):
            raise RuntimeError("Stored resource identities belong to a different run")
        snapshot = previous

    if args.command == "verify-teardown":
        return teardown(config, clients, snapshot)
    if args.command == "cleanup-logs":
        cloud.discover(clients["bedrock-agentcore-control"], snapshot)
        marker = config.private / "removed-logs.json"
        removed = json.loads(marker.read_text())["groups"] if marker.is_file() else []
        if any(
            cloud.cloud_read(
                clients["bedrock-agentcore-control"].get_agent_runtime, agentRuntimeId=identity
            )["status"]
            != "absent"
            for identity in snapshot.runtimes
        ):
            raise RuntimeError("Runtime absence must be established before deleting its log groups")
        removed.extend(cloud.cleanup_logs(clients["logs"], snapshot))
        write_json(marker, {"groups": removed})
        return 0

    capture(config, clients, snapshot)
    if args.command == "capture":
        write_json(config.private / "before-destroy.json", {"utc": utc_now()})
        return 0
    if args.command == "diagnose":
        return diagnose(config, clients, snapshot)

    cutoff = start + config.measurement_seconds
    try:
        with deadline(cutoff - monotonic()):
            inv, deployments = cloud.inventory(clients, snapshot, config.root, config.build_id)
            if args.expected_digest:
                inv["digest_matches_push"] = inv["image_digest"] == args.expected_digest
                inv["verified"] &= inv["digest_matches_push"]
    except DeadlineExpired:
        receipt(config, snapshot, "inventory", {"verified": False, "error": "inventory deadline"})
        return 1
    except (ClientError, BotoCoreError, RuntimeError, subprocess.TimeoutExpired) as error:
        details = (
            {"aws_error": aws_error(error)}
            if isinstance(error, ClientError)
            else {"error": type(error).__name__, "detail": str(error)}
        )
        receipt(config, snapshot, "inventory", {"verified": False, **details})
        return 1

    receipt(config, snapshot, "inventory", inv)
    if not inv["verified"]:
        return 1
    if args.command == "inventory":
        return 0
    return measure(config, clients, snapshot, inv, deployments, cutoff)


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect AgentCore runtime study evidence.")
    run_id = os.getenv("RUN_ID") or os.getenv("TF_VAR_experiment_run_id")
    parser.add_argument("--run-id", default=run_id, required=not run_id)
    parser.add_argument("--build-id", default=os.getenv("BUILD_ID"))
    parser.add_argument("--commit", default=os.getenv("SHOWCASE_COMMIT"))
    parser.add_argument("--output", type=Path, default=Path("results"))
    parser.add_argument("--expected-digest", default=os.getenv("IMAGE_DIGEST"))
    parser.add_argument(
        "--measurement-seconds", type=int, default=540, choices=range(1, 601), metavar="SECONDS"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in {
        "baseline": "Verify the run-specific baseline before creating resources",
        "inventory": "Collect and check Terraform and AWS resource inventory",
        "measure": "Check inventory and collect paired, live tool and log evidence",
        "capture": "Record resource identities before running Terraform destroy",
        "diagnose": "Collect runtime and snapshot startup diagnostics",
        "cleanup-logs": "Delete exact run-owned log groups after runtime deletion",
        "verify-teardown": "Verify resource absence after destroy and log cleanup",
    }.items():
        commands.add_parser(name, help=description)
    args = parser.parse_args()
    if args.commit and not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        parser.error("--commit must be a full Git commit SHA")
    try:
        return run(args)
    except ClientError as error:
        print(json.dumps(redact(aws_error(error))), file=sys.stderr)
    except (
        BotoCoreError,
        OSError,
        RuntimeError,
        ValidationError,
        subprocess.TimeoutExpired,
    ) as error:
        print(redact(str(error)), file=sys.stderr)
    return 1
