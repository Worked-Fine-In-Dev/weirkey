from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from weirkey import Client, WeirkeyError, scope


@pytest.fixture
def connect(app):  # type: ignore[no-untyped-def]
    def _connect(token: str) -> Client:
        return Client(http=TestClient(app, headers={"Authorization": f"Bearer {token}"}))

    return _connect


@pytest.fixture
def people(make_actor, staging) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return {"dev": make_actor("dev"), "lead": make_actor("lead")}


def test_plain_language_request_gets_a_decision(connect, people) -> None:  # type: ignore[no-untyped-def]
    with connect(people["dev"]["token"]) as wk:
        req = wk.request("restart the payments pods in staging")
    assert req["status"] == "pending_approval"
    assert req["scope"]["action"] == "kubernetes.rollout_restart"
    assert req["decisions"][-1]["outcome"] == "require_approval"


def test_wait_returns_once_an_approver_decides(
    connect, people, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    dev, lead = connect(people["dev"]["token"]), connect(people["lead"]["token"])
    pending = dev.request("restart the payments pods in staging")
    monkeypatch.setattr("weirkey.client.time.sleep", lambda _: lead.approve(pending["id"], "ok"))
    req = dev.wait(pending["id"], poll_interval=0)
    assert req["status"] == "approved"
    assert req["approvals"][0]["comment"] == "ok"


def test_request_with_wait_and_explicit_scope(
    connect, people, staging, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    dev, lead = connect(people["dev"]["token"]), connect(people["lead"]["token"])
    monkeypatch.setattr(
        "weirkey.client.time.sleep",
        lambda _: lead.deny(dev.list_requests("pending_approval")[0]["id"]),
    )
    req = dev.request(
        system=staging["id"],
        scope=scope("kubernetes.scale", ["deployment/web"], 600, {"replicas": 3}),
        wait=True,
        poll_interval=0,
    )
    assert req["status"] == "denied"
    assert req["scope"]["params"] == {"replicas": 3}


def test_wait_times_out(connect, people) -> None:  # type: ignore[no-untyped-def]
    dev = connect(people["dev"]["token"])
    pending = dev.request("restart the payments pods in staging")
    with pytest.raises(TimeoutError, match="pending_approval"):
        dev.wait(pending["id"], timeout=0)


def test_unscoped_request_does_not_wait(connect, people, staging) -> None:  # type: ignore[no-untyped-def]
    dev = connect(people["dev"]["token"])
    req = dev.request("do something vague", wait=True, timeout=0)
    assert req["status"] == "submitted"
    req = dev.set_scope(req["id"], staging["id"], scope("kubernetes.pods.logs", ["deployment/web"]))
    assert req["status"] == "pending_approval"


def test_api_errors_raise_weirkey_error(connect, people) -> None:  # type: ignore[no-untyped-def]
    dev = connect(people["dev"]["token"])
    pending = dev.request("restart the payments pods in staging")
    with pytest.raises(WeirkeyError) as err:
        dev.approve(pending["id"])
    assert err.value.status_code == 403


def test_missing_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEIRKEY_TOKEN", raising=False)
    with pytest.raises(WeirkeyError, match="WEIRKEY_TOKEN"):
        Client()


def test_unreachable_server() -> None:
    with pytest.raises(WeirkeyError, match="could not reach") as err:
        Client("http://127.0.0.1:9", "wk_x").whoami()
    assert err.value.status_code is None


def test_wait_never_sleeps_past_the_timeout(
    connect, people, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    dev = connect(people["dev"]["token"])
    pending = dev.request("restart the payments pods in staging")
    clock = [0.0]
    naps: list[float] = []

    def nap(seconds: float) -> None:
        naps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr("weirkey.client.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("weirkey.client.time.sleep", nap)
    with pytest.raises(TimeoutError):
        dev.wait(pending["id"], timeout=5, poll_interval=60)
    assert naps == [5]


def test_redirect_is_an_error() -> None:
    def gateway(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "https://wk.example/v1/actors/me"})

    http = httpx.Client(base_url="http://wk.example", transport=httpx.MockTransport(gateway))
    with pytest.raises(WeirkeyError, match="redirected to https://wk.example") as err:
        Client(http=http).whoami()
    assert err.value.status_code == 301


def test_execute_has_weirkey_make_the_change(connect, people, staging, app) -> None:  # type: ignore[no-untyped-def]
    from tests.test_execution import FakeExecutor

    app.state.executors = {"kubernetes": FakeExecutor()}
    dev, lead = connect(people["dev"]["token"]), connect(people["lead"]["token"])
    req = dev.request(
        system=staging["id"],
        scope=scope("kubernetes.scale", ["deployment/web"], 600, {"replicas": 3}),
    )
    lead.approve(req["id"])
    done = dev.execute(req["id"])
    assert done["status"] == "completed"
    assert done["execution"]["result"]["deployments"]


def test_admin_can_link_disable_and_revoke(connect, people) -> None:  # type: ignore[no-untyped-def]
    from tests.conftest import ADMIN_TOKEN

    admin, dev = connect(ADMIN_TOKEN), people["dev"]
    linked = admin.update_actor(dev["id"], external_id="slack:UDEV", approver=True)
    assert linked["external_id"] == "slack:UDEV" and linked["is_approver"] is True
    assert admin.update_actor(dev["id"], approver=False)["external_id"] == "slack:UDEV"
    assert admin.update_actor(dev["id"], external_id=None)["external_id"] is None

    fresh = connect(dev["token"]).rotate_token()
    with pytest.raises(WeirkeyError):
        connect(dev["token"]).whoami()
    assert connect(fresh).whoami()["id"] == dev["id"]

    assert admin.revoke_tokens(dev["id"]) == 1
    with pytest.raises(WeirkeyError):
        connect(fresh).whoami()

    issued = admin.issue_token(dev["id"], expires_in_days=7)
    assert issued["expires_at"]
    assert connect(issued["token"]).whoami()["id"] == dev["id"]
    mine = connect(issued["token"]).tokens()
    assert [t["last_used_at"] is not None for t in mine if not t["revoked"]] == [True]
    assert [t["id"] for t in admin.tokens(dev["id"])] == [t["id"] for t in mine]
    assert admin.update_actor(dev["id"], disabled=True)["disabled"] is True


def test_ids_cannot_reach_other_endpoints(connect, people, staging) -> None:  # type: ignore[no-untyped-def]
    dev, lead = connect(people["dev"]["token"]), connect(people["lead"]["token"])
    req = dev.request(
        system=staging["id"],
        scope=scope("kubernetes.scale", ["deployment/web"], 600, {"replicas": 3}),
    )
    lead.approve(req["id"])
    for bad in (f"{req['id']}/execute?", f"{req['id']}/execute#", f"{req['id']}/../x"):
        with pytest.raises(WeirkeyError):
            dev.cancel(bad)
    assert dev.get(req["id"])["status"] == "approved"


@pytest.mark.parametrize(
    "url",
    [
        "http://weirkey.test",
        "http://localhost.weirkey.test",
        "http://localhost@weirkey.test",
        "ftp://localhost",
    ],
)
def test_the_token_is_never_sent_over_plain_http(url: str) -> None:
    with pytest.raises(WeirkeyError, match="refusing to send your Weirkey token"):
        Client(url, "wk_x")


def test_an_insecure_url_from_the_environment_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEIRKEY_API_URL", "http://weirkey.test")
    monkeypatch.setenv("WEIRKEY_TOKEN", "wk_x")
    with pytest.raises(WeirkeyError, match="http://weirkey.test"):
        Client()


@pytest.mark.parametrize(
    "url",
    ["https://weirkey.test", "http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000"],
)
def test_https_and_loopback_urls_get_the_token(url: str) -> None:
    with Client(url, "wk_x") as wk:
        assert wk._http.auth is not None
