import json
import re
import signal
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from statistics import median
from time import monotonic, sleep
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError

from .config import FIXTURE, MODEL_ID, PLATFORMS, PROMPT, PROVIDER_VERSION, REGION, SKU, Deployment
from .server import aws_error

FILENAMES = {
    "inventory": "native-terraform-inventory-and-iam.json",
    "boot": "ecr-container-boot-and-cloudwatch.json",
    "latency": "paired-runtime-invocation-latency.json",
    "live": "nova-strands-tool-round-trip.json",
    "teardown": "teardown-resource-absence.json",
}
TRIALS = 5
ACCOUNT = re.compile(r"(?<!\d)\d{12}(?!\d)")
CREDENTIAL = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
HOME_PATH = re.compile(r"/(?:Users|home)/[^\s\"']+")
PROBE_DEADLINE = 30
LIVE_DEADLINE = 60


class DeadlineExpired(BaseException):
    """Bypass SDK exception wrappers when interrupting a blocked transport."""


@contextmanager
def deadline(seconds: float) -> Iterator[None]:
    if seconds <= 0:
        raise DeadlineExpired

    def expired(*_args: object) -> None:
        raise DeadlineExpired

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def redact(value: object, account: str = "") -> object:
    if isinstance(value, dict):
        return {str(redact(key, account)): redact(item, account) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item, account) for item in value]
    if isinstance(value, str):
        if account:
            value = value.replace(account, "<account>")
        value = ACCOUNT.sub("<account>", value)
        value = CREDENTIAL.sub("<credential>", value)
        return HOME_PATH.sub("<path>", value)
    return value


def write_json(path: Path, document: dict, *, account: str | None = None) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}")
    with tmp.open("x") as stream:
        tmp.chmod(0o600)
        json.dump(
            document if account is None else redact(document, account),
            stream,
            default=str,
            indent=2,
            sort_keys=True,
        )
        stream.write("\n")
    tmp.replace(path)


def metadata(commit: str, build_id: str) -> dict:
    return {
        "utc": utc_now(),
        "region": REGION,
        "showcase_commit": commit,
        "build_id": build_id,
        "provider_version": PROVIDER_VERSION,
        "dependencies": {name: version(name) for name in ("boto3", "botocore", "strands-agents")},
    }


def invoke(
    client_factory, deployment: Deployment, session: str, payload: dict, seconds: float
) -> dict:
    sample = {"utc": utc_now(), "nonce": payload["nonce"], "timeout": False}
    started = None
    progress = None
    try:
        # Start timing after client creation. Each call opens a new connection pool.
        with deadline(seconds), closing(client_factory()) as client:
            started = monotonic()
            response = client.invoke_agent_runtime(
                agentRuntimeArn=deployment.runtime_arn,
                qualifier=deployment.endpoint,
                runtimeSessionId=session,
                contentType="application/json",
                accept="application/json",
                payload=json.dumps(payload).encode(),
            )
            sample.update(
                status=response["statusCode"],
                request_id=response["ResponseMetadata"].get("RequestId"),
                session_matches=response.get("runtimeSessionId") == session,
            )
            with closing(response["response"]) as body:
                data = body.read(65537)
                progress = monotonic()
            if len(data) > 65536:
                raise ValueError("Response exceeds receipt limit")
            sample["reply"] = json.loads(data)
    except DeadlineExpired:
        sample["timeout"] = True
    except ClientError as error:
        sample["aws_error"] = aws_error(error)
    except (BotoCoreError, OSError, ValueError) as error:
        sample["error"] = type(error).__name__
    sample["latency_ms"] = (
        1000 * ((progress or monotonic()) - started) if started is not None else None
    )
    return sample


def marker_matches(sample: dict, platform: str, build: str) -> bool:
    reply = sample.get("reply")
    return (
        sample.get("status") == 200
        and sample.get("session_matches") is True
        and not sample["timeout"]
        and isinstance(reply, dict)
        and reply.get("nonce") == sample["nonce"]
        and reply.get("build_id") == build
        and reply.get("platform_label") == platform
        and re.fullmatch(r"[0-9a-f]{32}", str(reply.get("execution_id"))) is not None
    )


def paired_statistics(pairs: list[dict]) -> dict:
    # Count all observed markers, including first calls in otherwise invalid pairs.
    first_ids = Counter(pair["execution_id"] for pair in pairs if pair["execution_id"])
    by_platform = {}
    for pair in pairs:
        pair["fresh_execution"] = first_ids[pair["execution_id"]] == 1
        pair["valid"] = pair["same_execution"] and pair["fresh_execution"]

    for platform in PLATFORMS:
        attempted = [p for p in pairs if p["platform"] == platform]
        valid = [p for p in attempted if p["valid"]]
        first = [p["first"]["latency_ms"] for p in valid]
        repeat = [p["repeat"]["latency_ms"] for p in valid]
        deltas = [a - b for a, b in zip(first, repeat, strict=True)]
        by_platform[platform] = {
            "attempted_n": len(attempted),
            "valid_n": len(valid),
            "first_median_ms": median(first) if first else None,
            "repeat_median_ms": median(repeat) if repeat else None,
            "paired_deltas_ms": deltas,
            "paired_delta_median_ms": median(deltas) if deltas else None,
            "conclusion": (
                "inconclusive"
                if len(valid) != TRIALS
                else "first_slower"
                if median(first) > median(repeat)
                else "first_not_slower"
            ),
        }
    comparison = {}
    for key in ("first_median_ms", "repeat_median_ms", "paired_delta_median_ms"):
        v1, v2 = (by_platform[platform][key] for platform in PLATFORMS)
        comparison[key] = v2 - v1 if v1 is not None and v2 is not None else None
    return {"platforms": by_platform, "v2_minus_v1_ms": comparison}


def latency_trials(
    client_factory, deployments: dict[str, Deployment], build_id: str, cutoff: float
) -> list[dict]:
    pairs = []
    for trial in range(1, TRIALS + 1):
        order = PLATFORMS if trial % 2 else tuple(reversed(PLATFORMS))
        for platform in order:
            if monotonic() >= cutoff:
                return pairs
            deployment = deployments[platform]
            session = f"s-{uuid4().hex}"
            samples = []
            for _ in range(2):
                sample = invoke(
                    client_factory,
                    deployment,
                    session,
                    {"mode": "probe", "nonce": uuid4().hex},
                    min(PROBE_DEADLINE, cutoff - monotonic()),
                )
                matches = marker_matches(sample, platform, build_id)
                reply = sample.pop("reply", None)
                sample["reply_assertion"] = matches and reply.get("result") == "ok"
                sample["markers"] = (
                    {
                        key: reply[key]
                        for key in ("execution_id", "nonce", "build_id", "platform_label")
                    }
                    if matches
                    else None
                )
                samples.append(sample)
            first, repeat = samples
            pairs.append(
                {
                    "trial": trial,
                    "platform": platform,
                    "runtime_version": deployment.version,
                    "qualifier": deployment.endpoint,
                    "session_alias": f"{platform}-{trial}",
                    "first": first,
                    "repeat": repeat,
                    "execution_id": first["markers"]["execution_id"] if first["markers"] else None,
                    "same_execution": (
                        first["reply_assertion"]
                        and repeat["reply_assertion"]
                        and first["markers"]["execution_id"] == repeat["markers"]["execution_id"]
                    ),
                }
            )
    return pairs


def tool_verified(reply: dict) -> bool:
    exchanges = reply.get("exchanges", [])
    if len(exchanges) != 2 or reply.get("model_calls") != 2:
        return False
    first, second = exchanges
    uses = first["tool_use"]
    if len(uses) != 1 or first["tool_result"] or second["tool_use"]:
        return False
    use = uses[0]
    return (
        all(event["http_status"] == 200 and event["request_id"] for event in exchanges)
        and sum(event["usage"]["inputTokens"] for event in exchanges) <= 2048
        and all(event["usage"]["outputTokens"] <= 128 for event in exchanges)
        and use.get("name") == "lookup_inventory_code"
        and use.get("input") == {"sku": SKU}
        and bool(use.get("toolUseId"))
        and reply.get("executions") == [{"sku": SKU, "value": FIXTURE}]
        and second["tool_result"]
        == [{"toolUseId": use["toolUseId"], "status": "success", "content": [{"text": FIXTURE}]}]
        and FIXTURE in reply.get("answer", "")
        and FIXTURE not in PROMPT
    )


def live_trial(client_factory, deployment: Deployment, build_id: str, cutoff: float) -> dict:
    info = {
        "platform": "V2",
        "qualifier": deployment.endpoint,
        "runtime_version": deployment.version,
        "model_id": MODEL_ID,
    }
    if monotonic() >= cutoff:
        return {**info, "attempted_n": 0, "completed_n": 0, "outcome": "deadline"}
    sample = invoke(
        client_factory,
        deployment,
        f"s-{uuid4().hex}",
        {"mode": "live_tool", "nonce": uuid4().hex, "prompt": PROMPT},
        min(LIVE_DEADLINE, cutoff - monotonic()),
    )
    reply = sample.get("reply")
    matched = marker_matches(sample, "V2", build_id) and reply.get("model_id") == MODEL_ID
    sample["reply_assertion"] = matched
    outcome = "invocation_unverified"
    completed = 0
    if matched:
        if "aws_error" in reply:
            outcome = "model_aws_error"
        elif "error" in reply:
            outcome = "model_error"
        else:
            completed = int("answer" in reply)
            outcome = "verified" if tool_verified(reply) else "tool_assertion_failed"
    return {
        **info,
        "attempted_n": 1,
        "completed_n": completed,
        "outcome": outcome,
        "sample": sample,
    }


def pages(method, key: str, token_name: str = "nextToken", **kwargs) -> Iterator:
    seen = set()
    while True:
        reply = method(**kwargs)
        yield from reply.get(key, [])
        token = reply.get(token_name)
        if not token:
            return
        if token in seen:
            raise RuntimeError("Service returned a repeated pagination token")
        seen.add(token)
        kwargs[token_name] = token


def log_proof(logs, group: str, sample: dict) -> dict | None:
    markers = sample["markers"]
    try:
        for event in pages(
            logs.filter_log_events,
            "events",
            logGroupName=group,
            filterPattern=f'"{sample["nonce"]}"',
            startTime=int(datetime.fromisoformat(sample["utc"]).timestamp() * 1000) - 5000,
        ):
            try:
                message = json.loads(event["message"])
                if isinstance(message.get("message"), str):
                    message = json.loads(message["message"])
            except (ValueError, AttributeError):
                continue
            if (
                isinstance(message, dict)
                and all(message.get(key) == value for key, value in markers.items())
                and (message.get("outcome"), message.get("mode")) == ("ok", "probe")
            ):
                return {
                    "group": group,
                    "stream": event["logStreamName"],
                    "timestamp": event["timestamp"],
                    "ingestion_time": event["ingestionTime"],
                    "event": {**markers, "outcome": message["outcome"], "mode": message["mode"]},
                }
    except logs.exceptions.ResourceNotFoundException:
        return None
    return None


def boot_proofs(logs, deployments: dict[str, Deployment], pairs: list[dict], cutoff: float) -> dict:
    proofs = {platform: {"attempted_n": 0, "verified_n": 0} for platform in PLATFORMS}
    pending = {}
    for pair in pairs:
        platform = pair["platform"]
        if platform not in pending and pair["first"]["reply_assertion"]:
            pending[platform] = pair["first"]
            proofs[platform].update(attempted_n=1, sample=pair["first"])
    while pending and monotonic() < cutoff:
        for platform, sample in list(pending.items()):
            deployment = deployments[platform]
            group = f"/aws/bedrock-agentcore/runtimes/{deployment.runtime_id}-{deployment.endpoint}"
            try:
                with deadline(cutoff - monotonic()):
                    match = log_proof(logs, group, sample)
            except DeadlineExpired:
                return proofs
            except ClientError as error:
                proofs[platform]["aws_error"] = aws_error(error)
                del pending[platform]
                continue
            except (BotoCoreError, RuntimeError) as error:
                proofs[platform]["error"] = type(error).__name__
                del pending[platform]
                continue
            if match:
                proofs[platform].update(verified_n=1, log=match, aws_created=True)
                del pending[platform]
        if pending:
            sleep(max(0, min(2, cutoff - monotonic())))
    return proofs
