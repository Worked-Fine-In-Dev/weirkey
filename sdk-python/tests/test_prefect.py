"""Runs a Prefect flow with the Weirkey task against a mocked Weirkey API. Prefect pins an older
FastAPI than the server, so CI runs it in its own environment."""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from prefect import flow
from prefect.testing.utilities import prefect_test_harness

from weirkey import cli
from weirkey.client import Client
from weirkey.prefect import AccessNotGranted, request_access


@pytest.fixture(autouse=True, scope="module")
def prefect_api() -> Iterator[None]:
    with prefect_test_harness():
        yield


def weirkey_api(decision: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    req: dict[str, Any] = {"id": "r1", "system_id": "s1", "scope": None, "decisions": []}

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/v1/requests":
            req.update(status="pending_approval", scope=json.loads(request.content)["scope"])
        elif request.url.path.endswith("/cancel"):
            req["status"] = "cancelled"
        else:
            req["status"] = decision
        return httpx.Response(200, json=req)

    http = httpx.Client(base_url="http://weirkey", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(cli, "make_client", lambda: Client(http=http))
    return calls


def ask() -> dict[str, Any]:
    return request_access(
        "scale the GPU pool",
        system="s1",
        action="kubernetes.scale",
        resources=["deployment/gpu-pool"],
        params={"replicas": 8},
        timeout=5,
    )


@flow
def training() -> dict[str, Any]:
    return ask()


@flow
def training_with_submit() -> dict[str, Any]:
    return request_access.submit(
        "scale the GPU pool",
        system="s1",
        action="kubernetes.scale",
        resources=["deployment/gpu-pool"],
        params={"replicas": 8},
        timeout=5,
    ).result()


def test_approved(monkeypatch: pytest.MonkeyPatch) -> None:
    weirkey_api("approved", monkeypatch)
    shown = training()
    assert shown["status"] == "approved"
    assert shown["scope"]["params"] == {"replicas": 8}
    assert set(shown) == {"id", "status", "system_id", "scope", "policy"}


def test_runs_in_a_task_runner_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    weirkey_api("approved", monkeypatch)
    assert training_with_submit()["status"] == "approved"


def test_denied_fails_the_flow_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = weirkey_api("denied", monkeypatch)
    with pytest.raises(AccessNotGranted, match="r1 is denied, not approved"):
        training()
    assert calls.count("POST /v1/requests") == 1  # not retried


def test_never_cached() -> None:
    from prefect.cache_policies import NO_CACHE

    assert request_access.cache_policy is NO_CACHE
    assert request_access.retries == 0
