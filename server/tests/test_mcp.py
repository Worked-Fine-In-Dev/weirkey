import asyncio
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from weirkey import Client, WeirkeyError, scope
from weirkey.mcp_server import build_server


def call(server: MCPServer, tool: str, **args: Any) -> Any:
    result = asyncio.run(server.call_tool(tool, args))
    data = result.structured_content
    return data["result"] if set(data) == {"result"} else data


@pytest.fixture
def connect(app):  # type: ignore[no-untyped-def]
    def _connect(token: str) -> Client:
        return Client(http=TestClient(app, headers={"Authorization": f"Bearer {token}"}))

    return _connect


@pytest.fixture
def agent(make_actor, staging):  # type: ignore[no-untyped-def]
    owner = make_actor("dev")
    return make_actor("deploy-bot", kind="agent", owner_id=owner["id"])


@pytest.fixture
def server(connect, agent) -> MCPServer:  # type: ignore[no-untyped-def]
    return build_server(lambda: connect(agent["token"]))


@pytest.fixture(autouse=True)
def creds_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WEIRKEY_CREDENTIALS_DIR", str(tmp_path / "creds"))
    return tmp_path / "creds"


def test_tools_offered_to_agents(server: MCPServer) -> None:
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert names == {
        "request_access",
        "check_request",
        "execute_change",
        "get_credentials",
        "cancel_request",
        "list_my_requests",
        "list_systems",
    }
    assert not any("approve" in n for n in names)


def test_request_check_and_cancel(server: MCPServer, staging) -> None:  # type: ignore[no-untyped-def]
    req = call(server, "request_access", request="restart the payments pods in staging")
    assert req["status"] == "pending_approval"
    assert req["scope"]["resources"] == ["deployment/payments"]
    assert req["policy"]["outcome"] == "require_approval"
    assert "human must approve" in req["next"]
    assert call(server, "list_my_requests", status="pending_approval")[0]["id"] == req["id"]
    assert call(server, "list_systems") == [
        {k: staging[k] for k in ("id", "name", "kind", "environment")}
    ]
    assert call(server, "cancel_request", request_id=req["id"])["status"] == "cancelled"
    assert call(server, "check_request", request_id=req["id"])["next"].startswith("This request")


def test_list_my_requests_skips_other_peoples(connect, make_actor, agent) -> None:  # type: ignore[no-untyped-def]
    human = make_actor("alice")
    mine = call(build_server(lambda: connect(human["token"])), "request_access", request="x")
    call(build_server(lambda: connect(agent["token"])), "request_access", request="y")
    listed = call(build_server(lambda: connect(human["token"])), "list_my_requests")
    assert [r["id"] for r in listed] == [mine["id"]]


def test_wait_for_human_approval(
    server: MCPServer, connect, make_actor, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    lead = connect(make_actor("lead")["token"])
    req = call(server, "request_access", request="restart the payments pods in staging")
    monkeypatch.setattr("weirkey.client.time.sleep", lambda _: lead.approve(req["id"], "go"))
    done = call(server, "check_request", request_id=req["id"], wait_seconds=30)
    assert done["status"] == "approved"
    assert done["approvals"] == [{"verdict": "approve", "comment": "go"}]


def test_wait_times_out_with_current_status(server: MCPServer) -> None:
    req = call(
        server, "request_access", request="restart the payments pods in staging", wait_seconds=1
    )
    assert req["status"] == "pending_approval"


def test_unclear_request_says_what_to_do(server: MCPServer) -> None:
    req = call(server, "request_access", request="give me access", wait_seconds=600)
    assert req["status"] == "submitted"
    assert "naming the system" in req["next"]


def test_credentials_go_to_a_private_file(
    server: MCPServer, creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        Client,
        "credentials",
        lambda self, rid: {"kubeconfig": "SECRET", "expires_at": "soon", "resources": ["pod/p1"]},
    )
    out = call(server, "get_credentials", request_id="abcdef0123456789")
    assert "SECRET" not in str(out)
    assert out["resources"] == ["pod/p1"]
    assert out["usage"].endswith("kubectl logs pod/p1")
    path = Path(out["kubeconfig_path"])
    assert path.parent == creds_dir
    assert path.read_text() == "SECRET"
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(creds_dir.stat().st_mode) == 0o700


def test_credentials_replace_a_looser_existing_file(
    server: MCPServer, creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    creds_dir.mkdir(parents=True, exist_ok=True)
    old = creds_dir / "weirkey-abcdef01.kubeconfig"
    old.write_text("OLD")
    old.chmod(0o644)
    monkeypatch.setattr(
        Client, "credentials", lambda self, rid: {"kubeconfig": "SECRET", "expires_at": "soon"}
    )
    out = call(server, "get_credentials", request_id="abcdef0123456789")
    path = Path(out["kubeconfig_path"])
    assert path == old
    assert path.read_text() == "SECRET"
    assert [p.name for p in creds_dir.iterdir()] == [old.name]
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_failed_collection_keeps_an_existing_file(
    server: MCPServer, creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    creds_dir.mkdir(parents=True, exist_ok=True)
    old = creds_dir / "weirkey-abcdef01.kubeconfig"
    old.write_text("OLD")

    def refuse(self: Client, rid: str) -> dict[str, str]:
        raise WeirkeyError("409: already collected", 409)

    monkeypatch.setattr(Client, "credentials", refuse)
    with pytest.raises(ToolError, match="already collected"):
        call(server, "get_credentials", request_id="abcdef0123456789")
    assert old.read_text() == "OLD"
    assert [p.name for p in creds_dir.iterdir()] == [old.name]


def test_api_errors_become_tool_errors(server: MCPServer, creds_dir: Path) -> None:
    req = call(server, "request_access", request="restart the payments pods in staging")
    with pytest.raises(ToolError, match="409|not approved|approved"):
        call(server, "get_credentials", request_id=req["id"])
    assert list(creds_dir.iterdir()) == []


def test_weirkey_mcp_serves_over_stdio() -> None:
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "weirkey", "mcp"],
        env={**os.environ, "WEIRKEY_TOKEN": "wk_unused", "WEIRKEY_API_URL": "http://127.0.0.1:9"},
    )

    async def session() -> tuple[set[str], str]:
        async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
            await s.initialize()
            tools = {t.name for t in (await s.list_tools()).tools}
            failed = await s.call_tool("list_systems", {})
            return tools, failed.content[0].text  # type: ignore[union-attr]

    tools, error = asyncio.run(session())
    assert "request_access" in tools
    assert "could not reach Weirkey" in error


def test_execute_change_runs_an_approved_change(
    server: MCPServer, connect, make_actor, agent, staging, app
) -> None:  # type: ignore[no-untyped-def]
    from tests.test_execution import FakeExecutor

    app.state.executors = {"kubernetes": FakeExecutor()}
    with connect(agent["token"]) as wk:
        req = wk.request(
            system=staging["id"],
            scope=scope("kubernetes.scale", ["deployment/web"], 600, {"replicas": 3}),
        )
    connect(make_actor("lead")["token"]).approve(req["id"])
    out = call(server, "execute_change", request_id=req["id"])
    assert out["status"] == "completed"
    assert out["result"]["deployments"]
