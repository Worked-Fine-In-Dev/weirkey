import json
import os
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from tests.conftest import ADMIN_TOKEN, auth, seed_root_admin
from weirkey_server import evidence
from weirkey_server.api.app import create_app
from weirkey_server.config import Settings
from weirkey_server.db import Base
from weirkey_server.errors import PolicyUnavailableError
from weirkey_server.models import DecisionOutcome
from weirkey_server.policy import OPAPolicy, PolicyEngine, PolicyResult

SCOPE = {"action": "kubernetes.rollout_restart", "resources": ["deployment/payments"]}


def opa_with(handler: Callable[[httpx.Request], httpx.Response]) -> OPAPolicy:
    return OPAPolicy("http://opa", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_opa_decision_is_mapped() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        result = {"outcome": "allow", "reasons": ["ok"], "version": "v1"}
        return httpx.Response(200, json={"result": result})

    result = opa_with(handler).evaluate({"request": {"id": "r1"}})
    assert seen == {
        "path": "/v1/data/weirkey/decision",
        "body": {"input": {"request": {"id": "r1"}}},
    }
    assert (result.outcome, result.reasons, result.engine, result.version) == (
        DecisionOutcome.ALLOW,
        ["ok"],
        "opa",
        "v1",
    )


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"result": {"outcome": "maybe"}}),
        httpx.Response(200, json={"result": {"outcome": "allow"}}),
        httpx.Response(200, json={"result": {"outcome": "allow", "reasons": [], "version": "v1"}}),
        httpx.Response(200, json={"result": {"outcome": "allow", "reasons": ["ok"], "version": 1}}),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json=None),
        httpx.Response(200, json=["allow"]),
    ],
)
def test_opa_fails_closed(response: httpx.Response) -> None:
    with pytest.raises(PolicyUnavailableError):
        opa_with(lambda _: response).evaluate({})


def test_opa_unreachable_fails_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(PolicyUnavailableError):
        opa_with(handler).evaluate({})


def _client(settings: Settings, policy: PolicyEngine | None = None) -> Iterator[TestClient]:
    app = create_app(settings, policy)
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {ADMIN_TOKEN}"
        yield c
    Base.metadata.drop_all(app.state.engine)


def _setup(client: TestClient, env: str) -> tuple[str, str]:
    system = client.post(
        "/v1/systems", json={"name": f"{env}-cluster", "kind": "kubernetes", "environment": env}
    ).json()
    dev = client.post("/v1/actors", json={"kind": "human", "name": "dev"}).json()
    return system["id"], dev["token"]


def test_policy_outage_records_nothing(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    for client in _client(settings, opa_with(handler)):
        system_id, token = _setup(client, "staging")
        body = {"system_id": system_id, "scope": {**SCOPE, "duration_seconds": 600}}
        r = client.post("/v1/requests", json=body, headers=auth(token))
        assert r.status_code == 503
        assert client.get("/v1/requests").json() == []


@pytest.mark.skipif(
    not os.environ.get("WEIRKEY_TEST_DATABASE_URL", "").startswith("postgresql"),
    reason="SQLite serializes all transactions",
)
def test_policy_evaluation_does_not_hold_evidence_lock(settings: Settings) -> None:
    holder: dict[str, Any] = {}

    class AppendsEvidence:
        def evaluate(self, policy_input: dict[str, Any]) -> PolicyResult:
            with holder["app"].state.session_factory() as s:
                s.execute(text("SET LOCAL lock_timeout = '2s'"))
                evidence.record(s, "concurrent.write")
                s.commit()
            return PolicyResult(DecisionOutcome.ALLOW, ["ok"], "test", "1")

    for client in _client(settings, AppendsEvidence()):
        holder["app"] = client.app
        system_id, token = _setup(client, "staging")
        body = {"system_id": system_id, "scope": {**SCOPE, "duration_seconds": 600}}
        r = client.post("/v1/requests", json=body, headers=auth(token))
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "approved"
        assert client.get("/v1/evidence/verify").json()["valid"]


OPA_URL = os.environ.get("WEIRKEY_TEST_OPA_URL")


@pytest.mark.skipif(not OPA_URL, reason="set WEIRKEY_TEST_OPA_URL to run against a real OPA")
@pytest.mark.parametrize(
    ("env", "scope", "status"),
    [
        ("staging", {**SCOPE, "duration_seconds": 600}, "approved"),
        ("prod", {**SCOPE, "duration_seconds": 600}, "pending_approval"),
        ("staging", {**SCOPE, "resources": ["deployment/*"], "duration_seconds": 600}, "denied"),
        ("prod", {**SCOPE, "duration_seconds": 7200}, "denied"),
    ],
)
def test_starter_pack_end_to_end(
    settings: Settings, env: str, scope: dict[str, Any], status: str
) -> None:
    for client in _client(settings.model_copy(update={"opa_url": OPA_URL})):
        system_id, token = _setup(client, env)
        r = client.post(
            "/v1/requests", json={"system_id": system_id, "scope": scope}, headers=auth(token)
        )
        assert r.status_code == 201, r.text
        req = r.json()
        assert req["status"] == status
        decision = req["decisions"][-1]
        assert decision["engine"] == "opa"
        assert decision["policy_version"] == "starter-2"
