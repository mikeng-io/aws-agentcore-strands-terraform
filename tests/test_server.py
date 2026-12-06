import json
from unittest.mock import Mock
from uuid import UUID

import boto3
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from agentcore_strands_terraform import server
from agentcore_strands_terraform.config import FIXTURE, MODEL_ID, PROMPT, REGION, SKU, ServerConfig
from agentcore_strands_terraform.runner import tool_verified


def app_client():
    return TestClient(server.create_app(ServerConfig("release", "V2")))


def test_ping_does_not_mint_execution_id(monkeypatch, capsys):
    mint = Mock(side_effect=[UUID(int=1), UUID(int=2)])
    monkeypatch.setattr(server, "uuid4", mint)
    client = app_client()
    assert client.get("/ping").json() == {"status": "Healthy"}
    assert mint.call_count == 0
    first = client.post("/invocations", json={"mode": "probe", "nonce": "first"}).json()
    repeat = client.post("/invocations", json={"mode": "probe", "nonce": "repeat"}).json()
    assert first == {
        "nonce": "first",
        "platform_label": "V2",
        "build_id": "release",
        "execution_id": UUID(int=1).hex,
        "result": "ok",
    }
    assert repeat["execution_id"] == first["execution_id"]
    second = app_client().post("/invocations", json={"mode": "probe", "nonce": "other"}).json()
    assert second["execution_id"] == UUID(int=2).hex
    log = json.loads(capsys.readouterr().out.splitlines()[0])
    assert log == {
        **{key: value for key, value in first.items() if key != "result"},
        "mode": "probe",
        "outcome": "ok",
    }


def test_invalid_payload_never_creates_execution_id(monkeypatch):
    mint = Mock()
    monkeypatch.setattr(server, "uuid4", mint)
    response = app_client().post("/invocations", json={"mode": "probe", "nonce": " "})
    assert response.status_code == 422
    mint.assert_not_called()


def model_response(content, stop, request_id):
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop,
        "usage": {"inputTokens": 100, "outputTokens": 16, "totalTokens": 116},
        "metrics": {"latencyMs": 5},
        "ResponseMetadata": {"HTTPStatusCode": 200, "RequestId": request_id},
    }


def offline_model(monkeypatch, *responses):
    sdk = Mock()
    sdk.meta.region_name = REGION
    sdk.converse.side_effect = responses

    def client(_self, service_name, **kwargs):
        assert service_name == "bedrock-runtime"
        assert kwargs["region_name"] == REGION
        assert kwargs["config"].retries == {"total_max_attempts": 1}
        return sdk

    monkeypatch.setattr(boto3.Session, "client", client)
    return sdk.converse


def test_live_tool_runs_real_loop_against_mocked_converse(monkeypatch):
    calls = offline_model(
        monkeypatch,
        model_response(
            [
                {
                    "toolUse": {
                        "toolUseId": "tool1",
                        "name": "lookup_inventory_code",
                        "input": {"sku": SKU},
                    }
                }
            ],
            "tool_use",
            "request1",
        ),
        model_response([{"text": FIXTURE}], "end_turn", "request2"),
    )
    response = app_client().post(
        "/invocations", json={"mode": "live_tool", "nonce": "live", "prompt": PROMPT}
    )
    assert response.status_code == 200
    document = response.json()
    assert tool_verified(document), document
    assert calls.call_count == 2
    assert all(
        call.kwargs["modelId"] == MODEL_ID and call.kwargs["inferenceConfig"]["maxTokens"] == 128
        for call in calls.call_args_list
    )
    document["exchanges"][1]["tool_result"][0]["toolUseId"] = "different"
    assert not tool_verified(document)


def test_live_tool_preserves_sdk_throttle_without_retry(monkeypatch):
    calls = offline_model(
        monkeypatch,
        ClientError(
            {
                "Error": {"Code": "ThrottlingException", "Message": "Too many tokens per day."},
                "ResponseMetadata": {"HTTPStatusCode": 429, "RequestId": "request1"},
            },
            "Converse",
        ),
    )
    response = app_client().post(
        "/invocations", json={"mode": "live_tool", "nonce": "live", "prompt": PROMPT}
    )
    assert response.status_code == 200
    assert response.json()["aws_error"] == {
        "code": "ThrottlingException",
        "message": "Too many tokens per day.",
        "http_status": 429,
        "request_id": "request1",
        "operation": "Converse",
    }
    calls.assert_called_once()
