"""The Databricks wheel task, run against a real server."""

import base64
import json
import os
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from weirkey import cli, databricks
from weirkey.client import Client

from .test_cli import FixedPolicy
from .test_execution import FakeExecutor, fake  # noqa: F401

EXAMPLE = Path(__file__).parents[2] / "examples" / "databricks" / "databricks.yml"


@pytest.fixture
def as_dev(app, client: TestClient, make_actor, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    api = TestClient(app, headers={"Authorization": f"Bearer {dev['token']}"})
    monkeypatch.setattr(cli, "make_client", lambda: Client(http=api))


def scale(staging: dict[str, Any], *extra: str) -> list[str]:
    return [
        f"--system={staging['id']}",
        "--action=kubernetes.scale",
        "--resource=deployment/web",
        "--param=replicas=3",
        "--justification=databricks job run 7",
        *extra,
        "--",
        "scale web",
    ]


def test_approved_logs_only_what_the_job_needs(  # type: ignore[no-untyped-def]
    app,
    as_dev: None,
    staging: dict[str, Any],
    client: TestClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app.state.policy = FixedPolicy("allow")
    databricks.main(scale(staging))
    logged = json.loads(capsys.readouterr().out)
    assert set(logged) == {"id", "status", "system_id", "scope", "policy"}
    req = client.get(f"/v1/requests/{logged['id']}").json()
    assert req["status"] == "approved"
    assert req["scope"]["params"] == {"replicas": 3}
    assert req["justification"] == "databricks job run 7"


def test_denied_fails(app, as_dev: None, staging: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    app.state.policy = FixedPolicy("deny")
    with pytest.raises(SystemExit, match="is denied, not approved"):
        databricks.main(scale(staging))


def test_failed_change_fails(  # type: ignore[no-untyped-def]
    app,
    as_dev: None,
    staging: dict[str, Any],
    fake: FakeExecutor,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    app.state.policy = FixedPolicy("allow")
    fake.fail_run = True
    with pytest.raises(SystemExit) as exc:
        databricks.main(scale(staging, "--execute"))
    assert exc.value.code == 1
    assert "cluster said no" in capsys.readouterr().err


def test_undecided_is_cancelled(as_dev: None, staging: dict[str, Any], client: TestClient) -> None:
    with pytest.raises(SystemExit, match="is cancelled, not approved"):
        databricks.main(scale(staging, "--timeout=0"))
    (req,) = client.get("/v1/requests").json()
    assert req["status"] == "cancelled"


def test_text_may_look_like_an_option(  # type: ignore[no-untyped-def]
    app, as_dev: None, staging: dict[str, Any], client: TestClient
) -> None:
    app.state.policy = FixedPolicy("allow")
    args = scale(staging)[:-1] + ["--secret-scope=x"]
    databricks.main(args)  # no secret is read: the text isn't an option
    (req,) = client.get("/v1/requests").json()
    assert req["raw_text"] == "--secret-scope=x"


def test_bad_option_is_a_usage_error(
    as_dev: None, client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        databricks.main(["--no-such-option", "--", "scale web"])
    assert exc.value.code == 2
    assert "No such option" in capsys.readouterr().err
    assert client.get("/v1/requests").json() == []


@pytest.mark.parametrize("given", [["--secret-scope", "wk"], ["--secret-scope=wk"]])
def test_reads_weirkey_from_the_secret_scope(  # type: ignore[no-untyped-def]
    app, as_dev: None, staging: dict[str, Any], monkeypatch: pytest.MonkeyPatch, given: list[str]
) -> None:
    from databricks.sdk._base_client import _BaseClient

    secrets = {("wk", "url"): "https://weirkey.example.com", ("wk", "token"): "agent-token"}
    asked = []

    def do(self: _BaseClient, method: str, url: str, query: Any = None, **kw: Any) -> Any:
        if url.endswith("/.well-known/databricks-config"):
            raise ConnectionError("offline")  # the SDK's optional discovery probe
        assert (method, url) == ("GET", "https://dbc.example.com/api/2.0/secrets/get")
        asked.append((query["scope"], query["key"]))
        return {"value": base64.b64encode(secrets[query["scope"], query["key"]].encode()).decode()}

    monkeypatch.setattr(_BaseClient, "do", do)
    monkeypatch.setenv("DATABRICKS_HOST", "https://dbc.example.com")
    monkeypatch.setenv("DATABRICKS_TOKEN", "databricks-token")
    monkeypatch.setenv("WEIRKEY_API_URL", "unset")
    monkeypatch.setenv("WEIRKEY_TOKEN", "unset")
    app.state.policy = FixedPolicy("allow")
    databricks.main([*given, *scale(staging)])
    assert sorted(asked) == [("wk", "token"), ("wk", "url")]
    assert os.environ["WEIRKEY_API_URL"] == "https://weirkey.example.com"
    assert os.environ["WEIRKEY_TOKEN"] == "agent-token"


def test_secret_scope_needs_a_value() -> None:
    with pytest.raises(SystemExit, match="needs a value"):
        databricks.main(["--secret-scope"])
    with pytest.raises(SystemExit, match="needs a value"):
        databricks.main(["--secret-scope="])


def test_entry_point_and_example_bundle() -> None:
    (ep,) = entry_points(group="databricks", name="request_access")
    assert ep.dist is not None and ep.dist.name == "weirkey"
    assert ep.load() is databricks.main
    bundle = yaml.safe_load(EXAMPLE.read_text())
    task = bundle["resources"]["jobs"]["training"]["tasks"][0]["python_wheel_task"]
    assert (task["package_name"], task["entry_point"]) == ("weirkey", "request_access")
    assert task["parameters"][-2:] == ["--", "scale the GPU pool for training"]
