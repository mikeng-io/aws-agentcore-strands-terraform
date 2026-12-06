import os
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

REGION = "us-east-1"
MODEL_ID = "amazon.nova-micro-v1:0"
SKU = "HK-42"
FIXTURE = "INV-7F2C"
PROMPT = f"Use lookup_inventory_code once for SKU {SKU}. Reply with only the returned code."
PLATFORMS = ("V1", "V2")
ENDPOINT = "Study"
PROVIDER_VERSION = "6.68.0"


@dataclass(frozen=True)
class ServerConfig:
    build_id: str
    platform_label: str

    @classmethod
    def from_env(cls) -> "ServerConfig":
        return cls(os.getenv("BUILD_ID", "local"), os.getenv("PLATFORM_LABEL", "local"))


class Deployment(BaseModel):
    runtime_id: str
    runtime_arn: str
    version: str
    endpoint: str
    endpoint_arn: str


class Snapshot(BaseModel):
    run_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,30}$")
    account: str = Field(pattern=r"^[0-9]{12}$")
    workloads: set[str] = Field(default_factory=set)
    runtimes: dict[str, set[str]] = Field(default_factory=dict)

    @property
    def name(self) -> str:
        return f"study-{self.run_id}"

    @property
    def runtime_names(self) -> set[str]:
        prefix = self.name.replace("-", "_")
        return {f"{prefix}_{platform.lower()}" for platform in PLATFORMS}


@dataclass(frozen=True)
class StudyConfig:
    root: Path
    output: Path
    private: Path
    commit: str
    build_id: str
    measurement_seconds: int
