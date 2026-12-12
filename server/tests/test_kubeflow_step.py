"""The body of the Kubeflow component, run against a real server (kfp itself isn't needed)."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from weirkey import cli
from weirkey._kubeflow_step import request_access
from weirkey.client import Client

from .test_cli import FixedPolicy


@pytest.fixture
def as_dev(app, client: TestClient, make_actor, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    api = TestClient(app, headers={"Authorization": f"Bearer {dev['token']}"})
    monkeypatch.setattr(cli, "make_client", lambda: Client(http=api))


def scale(staging: dict[str, Any], **kw: Any) -> Callable[[], str]:
    return lambda: request_access(
        "scale web",
        system=staging["id"],
        action="kubernetes.scale",
        resources=["deployment/web"],
        params={"replicas": 3.0},
        justification="pipeline run 7",
        **kw,
    )


def test_approved_returns_only_the_id(  # type: ignore[no-untyped-def]
    app,
    as_dev: None,
    staging: dict[str, Any],
    client: TestClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app.state.policy = FixedPolicy("allow")
    request_id = scale(staging)()
    req = client.get(f"/v1/requests/{request_id}").json()
    assert req["status"] == "approved"
    assert req["scope"]["params"] == {"replicas": 3}  # KFP's 3.0, back to a whole number
    assert req["scope"]["resources"] == ["deployment/web"]
    assert req["justification"] == "pipeline run 7"
    assert request_id in capsys.readouterr().out


def test_denied_fails(app, as_dev: None, staging: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    app.state.policy = FixedPolicy("deny")
    with pytest.raises(RuntimeError, match="is denied, not approved"):
        scale(staging)()


def test_undecided_is_cancelled(as_dev: None, staging: dict[str, Any], client: TestClient) -> None:
    with pytest.raises(RuntimeError, match="is cancelled, not approved"):
        scale(staging, timeout_seconds=0)()
    (req,) = client.get("/v1/requests").json()
    assert req["status"] == "cancelled"


def test_unscoped_text_fails(as_dev: None, client: TestClient) -> None:
    with pytest.raises(RuntimeError, match=r"\(not created\)"):
        request_access("give me something")
    (req,) = client.get("/v1/requests").json()
    assert req["status"] == "cancelled"


def test_failed_change_fails(app, as_dev: None, staging: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    app.state.policy = FixedPolicy("allow")
    with pytest.raises(RuntimeError, match="not completed"):
        scale(staging, execute=True)()
