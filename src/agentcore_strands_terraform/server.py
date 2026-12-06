import json
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from uuid import uuid4

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field
from strands import Agent, tool
from strands.models import BedrockModel

from .config import FIXTURE, MODEL_ID, REGION, SKU, ServerConfig


class Probe(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["probe"]
    nonce: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")


class LiveTool(Probe):
    mode: Literal["live_tool"]
    prompt: str = Field(min_length=1, max_length=120, pattern=r"^[ -~]+$")


class BudgetExceeded(RuntimeError):
    pass


def aws_error(error: ClientError) -> dict:
    metadata = error.response["ResponseMetadata"]
    details = error.response["Error"]
    return {
        "operation": error.operation_name,
        "code": details["Code"],
        "message": details["Message"],
        "http_status": metadata["HTTPStatusCode"],
        "request_id": metadata.get("RequestId"),
    }


def live_tool(prompt: str) -> dict:
    executions = []
    exchanges = []
    failure = None
    budget_exhausted = False
    model_calls = 0
    input_tokens = 0
    admitted_until = monotonic() + 28

    @tool
    def lookup_inventory_code(sku: str) -> str:
        """Look up the inventory code for a SKU."""
        value = FIXTURE if sku == SKU else "unknown"
        executions.append({"sku": sku, "value": value})
        return value

    model = BedrockModel(
        model_id=MODEL_ID,
        region_name=REGION,
        streaming=False,
        max_tokens=128,
        temperature=0,
        boto_client_config=Config(
            retries={"total_max_attempts": 1},
            connect_timeout=2,
            read_timeout=8,
        ),
    )
    converse = model.client.converse

    def record_converse(**request: dict) -> dict:
        nonlocal failure, model_calls, input_tokens, budget_exhausted
        if failure is not None:
            # Prevent provider-level request rewrites from sending a second AWS request.
            raise failure
        # Bound the prompt, schema and replayed messages before sending each request.
        # Reserve space for framing and use returned usage to bound the running total.
        text = json.dumps({key: request[key] for key in ("messages", "toolConfig")})
        if (
            model_calls >= 3
            or monotonic() >= admitted_until
            or len(text.encode()) > 900
            or input_tokens + len(text.encode()) + 40 > 2048
        ):
            budget_exhausted = True
            raise BudgetExceeded("Model call, time, or input budget reached")
        model_calls += 1
        submitted = [
            item["toolResult"]
            for item in request["messages"][-1]["content"]
            if "toolResult" in item
        ]
        try:
            response = converse(**request)
        except ClientError as error:
            failure = error
            raise
        metadata = response["ResponseMetadata"]
        usage = response["usage"]
        input_tokens += usage["inputTokens"]
        exchanges.append(
            {
                "operation": "Converse",
                "request_id": metadata.get("RequestId"),
                "http_status": metadata["HTTPStatusCode"],
                "tool_use": [
                    item["toolUse"]
                    for item in response["output"]["message"]["content"]
                    if "toolUse" in item
                ],
                "tool_result": submitted,
                "usage": usage,
            }
        )
        return response

    model.client.converse = record_converse
    evidence = {
        "model_id": MODEL_ID,
        "region": REGION,
        "exchanges": exchanges,
        "executions": executions,
    }
    try:
        result = Agent(
            model=model, tools=[lookup_inventory_code], callback_handler=None, retry_strategy=None
        )(prompt)
        answer = "".join(item.get("text", "") for item in result.message["content"])
        return {**evidence, "answer": answer, "model_calls": model_calls}
    except Exception as error:
        if failure is not None:
            return {**evidence, "aws_error": aws_error(failure), "model_calls": model_calls}
        if budget_exhausted:
            return {**evidence, "error": "BudgetExceeded", "model_calls": model_calls}
        if isinstance(error, BotoCoreError):
            return {**evidence, "error": type(error).__name__, "model_calls": model_calls}
        raise
    finally:
        model.client.close()


def create_app(config: ServerConfig | None = None) -> FastAPI:
    config = config or ServerConfig.from_env()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    execution_id = None
    lock = Lock()

    @app.get("/ping")
    def ping() -> dict:
        return {"status": "Healthy"}

    @app.post("/invocations")
    def invoke(payload: Annotated[LiveTool | Probe, Field(discriminator="mode")]) -> dict:
        nonlocal execution_id
        with lock:
            if execution_id is None:
                execution_id = uuid4().hex
        markers = {
            "nonce": payload.nonce,
            "build_id": config.build_id,
            "execution_id": execution_id,
            "platform_label": config.platform_label,
        }
        result = live_tool(payload.prompt) if isinstance(payload, LiveTool) else {"result": "ok"}
        outcome = "error" if "aws_error" in result or "error" in result else "ok"
        print(json.dumps({**markers, "mode": payload.mode, "outcome": outcome}), flush=True)
        return {**result, **markers}

    return app


app = create_app()
