"""CrewAI pins `mcp<2`, so these run in their own environment; see CI."""

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("crewai")

from crewai import Agent, Crew, Task  # noqa: E402
from crewai.llms.base_llm import BaseLLM  # noqa: E402
from crewai.tools import BaseTool  # noqa: E402

from weirkey import Client  # noqa: E402
from weirkey.crewai import WEIRKEY_INSTRUCTIONS, weirkey_tools  # noqa: E402

REQUEST = {
    "id": "abcdef0123456789",
    "status": "pending_approval",
    "system_id": "staging",
    "scope": {"action": "restart", "resources": ["deployment/payments"]},
    "decisions": [{"outcome": "require_approval", "reasons": ["prod-like"]}],
    "approvals": [],
    "expires_at": None,
}


class FakeWeirkey:
    def __init__(self) -> None:
        self.status = "pending_approval"
        self.credentials: httpx.Response = httpx.Response(
            200, json={"kubeconfig": "SECRET", "expires_at": "soon"}
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/requests":
            assert json.loads(request.content)["text"] == "restart payments in staging"
            return httpx.Response(200, json={**REQUEST, "status": self.status})
        if path == "/v1/requests/abcdef0123456789/cancel":
            self.status = "cancelled"
        if path == "/v1/requests/abcdef0123456789/credentials":
            return self.credentials
        if path.startswith("/v1/requests/abcdef0123456789"):
            return httpx.Response(200, json={**REQUEST, "status": self.status})
        if path == "/v1/requests":
            return httpx.Response(200, json=[{**REQUEST, "status": self.status}])
        if path == "/v1/systems":
            system = {"id": "s1", "name": "staging", "kind": "kubernetes", "environment": "dev"}
            return httpx.Response(200, json=[{**system, "config": {"secret": "x"}}])
        return httpx.Response(404, json={"detail": "request not found"})


@pytest.fixture
def api() -> FakeWeirkey:
    return FakeWeirkey()


@pytest.fixture
def tools(api: FakeWeirkey) -> dict[str, BaseTool]:
    def connect() -> Client:
        return Client(http=httpx.Client(base_url="http://wk", transport=httpx.MockTransport(api)))

    return {t.name: t for t in weirkey_tools(connect)}


@pytest.fixture(autouse=True)
def creds_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WEIRKEY_CREDENTIALS_DIR", str(tmp_path / "creds"))
    return tmp_path / "creds"


def test_same_tools_as_the_mcp_server(tools: dict[str, BaseTool]) -> None:
    assert list(tools) == [
        "request_access",
        "check_request",
        "execute_change",
        "get_credentials",
        "cancel_request",
        "list_my_requests",
        "list_systems",
    ]
    request = tools["request_access"]
    assert request.description.startswith("Ask for infrastructure access in plain language.")
    schema = request.args_schema.model_json_schema()
    assert set(schema["properties"]) == {"request", "system", "justification", "wait_seconds"}
    assert schema["required"] == ["request"]
    assert "approve" in WEIRKEY_INSTRUCTIONS


def test_include_picks_tools() -> None:
    picked = weirkey_tools(include=["request_access", "check_request"])
    assert [t.name for t in picked] == ["request_access", "check_request"]
    with pytest.raises(ValueError, match="approve_request"):
        weirkey_tools(include=["approve_request"])


def test_request_check_and_cancel(tools: dict[str, BaseTool]) -> None:
    req = json.loads(tools["request_access"].run(request="restart payments in staging"))
    assert req["status"] == "pending_approval"
    assert req["policy"] == {"outcome": "require_approval", "reasons": ["prod-like"]}
    assert "human must approve" in req["next"]
    assert json.loads(tools["list_my_requests"].run())[0]["id"] == req["id"]
    assert json.loads(tools["cancel_request"].run(request_id=req["id"]))["status"] == "cancelled"
    assert json.loads(tools["check_request"].run(request_id=req["id"]))["status"] == "cancelled"
    assert json.loads(tools["list_systems"].run()) == [
        {"id": "s1", "name": "staging", "kind": "kubernetes", "environment": "dev"}
    ]


def test_api_errors_go_back_to_the_model(
    tools: dict[str, BaseTool], api: FakeWeirkey, creds_dir: Path
) -> None:
    api.credentials = httpx.Response(409, json={"detail": "request is not approved"})
    out = tools["get_credentials"].run(request_id="abcdef0123456789")
    assert out == "Weirkey error: 409: request is not approved"
    assert list(creds_dir.iterdir()) == []
    missing = tools["check_request"].run(request_id="nope")
    assert missing == "Weirkey error: 404: request not found"


def test_credentials_stay_out_of_the_model(tools: dict[str, BaseTool]) -> None:
    out = tools["get_credentials"].run(request_id="abcdef0123456789")
    assert "SECRET" not in out
    assert Path(json.loads(out)["kubeconfig_path"]).read_text() == "SECRET"


class Scripted(BaseLLM):
    """Calls request_access on the first turn, then answers with the tool's result."""

    def call(self, messages: Any, *args: Any, **kwargs: Any) -> str:
        if not isinstance(messages, str):
            messages = "\n".join(str(m["content"]) for m in messages)
        if seen := re.search(r"Observation:\s*(\{.*?\})\s*$", messages, re.S | re.M):
            return f"Thought: I have the result.\nFinal Answer: {seen.group(1)}"
        return (
            "Thought: I need access.\nAction: request_access\n"
            'Action Input: {"request": "restart payments in staging"}'
        )

    def supports_function_calling(self) -> bool:
        return False


def test_agent_requests_access(tools: dict[str, BaseTool]) -> None:
    agent = Agent(
        role="ops",
        goal="Restart payments in staging",
        backstory=WEIRKEY_INSTRUCTIONS,
        tools=list(tools.values()),
        llm=Scripted(model="scripted"),
    )
    task = Task(
        description="Restart payments in staging", expected_output="the request", agent=agent
    )
    result = Crew(agents=[agent], tasks=[task]).kickoff()
    assert json.loads(result.raw)["status"] == "pending_approval"


def test_results_are_never_cached(api: FakeWeirkey, tools: dict[str, BaseTool]) -> None:
    agent = Agent(
        role="ops",
        goal="Restart payments in staging",
        backstory=WEIRKEY_INSTRUCTIONS,
        tools=list(tools.values()),
        llm=Scripted(model="scripted"),
    )
    task = Task(
        description="Restart payments in staging", expected_output="the request", agent=agent
    )
    crew = Crew(agents=[agent], tasks=[task], cache=True)
    assert json.loads(crew.kickoff().raw)["status"] == "pending_approval"
    api.status = "approved"
    assert json.loads(crew.kickoff().raw)["status"] == "approved"
