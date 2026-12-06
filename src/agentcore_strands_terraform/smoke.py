"""Smoke-test the built image over loopback with its network disabled."""

import json
import os
import subprocess
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import Request, urlopen


def smoke() -> None:
    with subprocess.Popen(
        [
            "/app/.venv/bin/uvicorn",
            "agentcore_strands_terraform.server:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8080",
        ],
    ) as server:
        try:
            cutoff = monotonic() + 10
            while True:
                try:
                    with urlopen("http://127.0.0.1:8080/ping", timeout=1) as response:
                        assert json.load(response) == {"status": "Healthy"}
                    break
                except URLError:
                    if monotonic() >= cutoff or server.poll() is not None:
                        raise
                    sleep(0.1)
            request = Request(
                "http://127.0.0.1:8080/invocations",
                data=b'{"mode":"probe","nonce":"smoke"}',
                headers={"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=2) as response:
                probe = json.load(response)
            assert (probe["result"], probe["nonce"], probe["build_id"]) == (
                "ok",
                "smoke",
                os.environ["BUILD_ID"],
            )
            assert len(probe["execution_id"]) == 32
        finally:
            server.terminate()


if __name__ == "__main__":
    smoke()
