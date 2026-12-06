import io
import json
from time import monotonic, sleep
from unittest.mock import Mock

from agentcore_strands_terraform.config import Deployment
from agentcore_strands_terraform.runner import invoke, paired_statistics, redact, write_json


def pair(platform, marker, first, repeat, same=True):
    return {
        "platform": platform,
        "execution_id": marker,
        "same_execution": same,
        "first": {"latency_ms": first},
        "repeat": {"latency_ms": repeat},
    }


def test_statistics_keep_failed_pair_and_detect_reused_snapshot_marker():
    pairs = [pair("V1", f"a-{i}", 200 + i, 100 + i) for i in range(5)]
    pairs += [pair("V2", f"b-{i}", 60, 70) for i in range(4)]
    pairs += [pair("V2", "b-3", 60, 70)]
    stats = paired_statistics(pairs)
    assert stats["platforms"]["V1"]["conclusion"] == "first_slower"
    assert stats["platforms"]["V1"]["paired_delta_median_ms"] == 100
    assert stats["platforms"]["V2"]["attempted_n"] == 5
    assert stats["platforms"]["V2"]["valid_n"] == 3
    assert stats["platforms"]["V2"]["conclusion"] == "inconclusive"
    assert stats["v2_minus_v1_ms"]["first_median_ms"] == -142
    assert not pairs[-1]["valid"] and not pairs[-2]["valid"]


def test_full_reversed_pairs_preserve_measured_direction():
    samples = [
        pair(platform, f"{platform}-{i}", 60, 90) for platform in ("V1", "V2") for i in range(5)
    ]
    assert paired_statistics(samples)["platforms"]["V2"]["conclusion"] == "first_not_slower"


def test_redaction_removes_identifiers_from_values_and_keys(tmp_path):
    number = "9" * 12
    host_path = "/" + "Users" + "/name/work"
    data = {
        f"{number}.dkr.test": [
            f"arn:aws:iam::{number}:role/study",
            host_path,
            "AS" + "IA" + "A" * 16,
            "sha256:" + "f" * 64,
        ]
    }
    path = tmp_path / "receipt.json"
    write_json(path, data, account=number)
    assert json.loads(path.read_text()) == redact(data, number)
    assert number not in path.read_text()
    assert host_path not in path.read_text()
    assert "<credential>" in path.read_text()
    assert "sha256:" + "f" * 64 in path.read_text()


def deployment():
    return Deployment(
        runtime_id="test", runtime_arn="test", version="1", endpoint="Study", endpoint_arn="test"
    )


def test_invoke_records_named_qualifier_and_complete_body():
    client = Mock()
    body = io.BytesIO(b'{"value":"done"}')
    client.invoke_agent_runtime.return_value = {
        "response": body,
        "statusCode": 200,
        "runtimeSessionId": "session",
        "ResponseMetadata": {"RequestId": "request"},
    }
    sample = invoke(lambda: client, deployment(), "session", {"nonce": "n"}, 2)
    assert sample["reply"] == {"value": "done"}
    assert sample["session_matches"] is True and not sample["timeout"]
    assert body.closed and client.close.called
    assert client.invoke_agent_runtime.call_args.kwargs["qualifier"] == "Study"


def test_deadline_interrupts_full_body_read():
    client = Mock()
    body = Mock()
    body.read.side_effect = lambda _size: sleep(1)
    client.invoke_agent_runtime.return_value = {
        "response": body,
        "statusCode": 200,
        "runtimeSessionId": "session",
        "ResponseMetadata": {"RequestId": "request"},
    }
    start = monotonic()
    result = invoke(lambda: client, deployment(), "session", {"nonce": "n"}, 0.03)
    assert result["timeout"] and monotonic() - start < 0.5
    body.close.assert_called_once()
    client.close.assert_called_once()


def test_log_proof_uses_exact_markers_and_follows_empty_page():
    from agentcore_strands_terraform.runner import log_proof

    logs = Mock()
    markers = {"build_id": "build", "nonce": "match", "platform_label": "V2", "execution_id": "id"}
    event = {"eventId": "event", "timestamp": 1, "ingestionTime": 2, "logStreamName": "stream"}
    message = {**markers, "outcome": "ok", "mode": "probe"}
    logs.filter_log_events.side_effect = [
        {"events": [], "nextToken": "more"},
        {
            "events": [
                {**event, "message": json.dumps({**message, "build_id": "wrong"})},
                {**event, "message": json.dumps(message)},
            ]
        },
    ]
    proof = log_proof(
        logs, "group", {"markers": markers, "nonce": "match", "utc": "2026-12-06T00:00:00+00:00"}
    )
    assert proof == {
        "group": "group",
        "stream": "stream",
        "timestamp": 1,
        "ingestion_time": 2,
        "event": message,
    }
    assert logs.filter_log_events.call_args.kwargs["nextToken"] == "more"
