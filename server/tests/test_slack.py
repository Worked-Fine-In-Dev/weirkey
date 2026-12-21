import hashlib
import hmac
import json
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text as sa_text
from sqlalchemy import update

from tests.conftest import ADMIN_TOKEN, auth, seed_root_admin
from weirkey_server.api.app import create_app
from weirkey_server.config import Settings
from weirkey_server.db import Base
from weirkey_server.models import AccessRequest, Actor, DecisionOutcome
from weirkey_server.policy import PolicyEngine, PolicyResult
from weirkey_server.slack import (
    APPROVE_ACTION,
    DENY_ACTION,
    ApprovalCard,
    SlackClient,
    clip,
    duration_text,
    escape,
    verify_signature,
)

SECRET = "slack-signing-secret"
RESPONSE_URL = "https://hooks.slack.test/actions/T1/1/abc"
SCOPE = {
    "action": "kubernetes.rollout_restart",
    "resources": ["deployment/payments"],
    "duration_seconds": 1800,
    "params": {"namespace": "payments"},
}


class FakeSlack:
    def __init__(self, status: int = 200) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.status = status

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((str(request.url), json.loads(request.content)))
        if self.status != 200:
            return httpx.Response(self.status)
        return httpx.Response(200, json={"ok": True})

    def posts(self) -> list[dict[str, Any]]:
        return [body for url, body in self.calls if url.endswith("/chat.postMessage")]

    def replies(self) -> list[dict[str, Any]]:
        return [body for url, body in self.calls if url == RESPONSE_URL]


class Allow:
    def evaluate(self, policy_input: dict[str, Any]) -> PolicyResult:
        return PolicyResult(DecisionOutcome.ALLOW, ["low risk"], "test", "1")


def _slack_client(  # type: ignore[no-untyped-def]
    settings: Settings, fake: FakeSlack, policy: PolicyEngine | None = None, secret: str = SECRET
):
    settings = settings.model_copy(
        update={
            "slack_signing_secret": SecretStr(secret),
            "slack_bot_token": SecretStr("xoxb-test"),
            "slack_approval_channel": "C_APPROVALS",
        }
    )
    client = SlackClient(
        "xoxb-test", "https://slack.test/api", transport=httpx.MockTransport(fake.handler)
    )
    app = create_app(settings, policy=policy, slack_client=client)
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {ADMIN_TOKEN}"
        yield c
    Base.metadata.drop_all(app.state.engine)


@pytest.fixture
def fake() -> FakeSlack:
    return FakeSlack()


@pytest.fixture
def sc(settings: Settings, fake: FakeSlack) -> Iterator[TestClient]:
    yield from _slack_client(settings, fake)


def _admin(c: TestClient) -> dict[str, str]:
    body = {"kind": "human", "name": "other-admin", "is_admin": True}
    return auth(c.post("/v1/actors", json=body).json()["token"])


def _actor(
    c: TestClient,
    name: str,
    slack_id: str | None = None,
    kind: str = "human",
    owner: str | None = None,
) -> dict[str, Any]:
    body = {"kind": kind, "name": name, "owner_id": owner, "is_approver": kind == "human"}
    if slack_id:
        body["external_id"] = f"slack:{slack_id}"
    headers = {}
    if kind == "human":
        # Each person is set up by their own admin, so no one admin controls two people.
        setup = {"kind": "human", "name": f"{name}-admin", "is_admin": True}
        headers = auth(c.post("/v1/actors", json=setup).json()["token"])
    r = c.post("/v1/actors", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def _system(c: TestClient) -> str:
    r = c.post(
        "/v1/systems",
        json={"name": "staging-cluster", "kind": "kubernetes", "environment": "staging"},
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def _signed(body: str, secret: str = SECRET, ts: int | None = None) -> dict[str, str]:
    stamp = str(ts if ts is not None else int(time.time()))
    sig = hmac.new(secret.encode(), f"v0:{stamp}:{body}".encode(), hashlib.sha256).hexdigest()
    return {
        "X-Slack-Request-Timestamp": stamp,
        "X-Slack-Signature": f"v0={sig}",
        "Content-Type": "application/x-www-form-urlencoded",
    }


def _post(c: TestClient, path: str, form: dict[str, str], **sign: Any) -> httpx.Response:
    body = urlencode(form)
    return c.post(path, content=body, headers=_signed(body, **sign))


def _click(
    c: TestClient, slack_id: str, request_id: str, action: str = APPROVE_ACTION
) -> httpx.Response:
    payload = {
        "type": "block_actions",
        "user": {"id": slack_id},
        "response_url": RESPONSE_URL,
        "actions": [{"action_id": action, "value": request_id}],
        "message": {
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": "card"}},
                {"type": "actions", "elements": []},
            ]
        },
    }
    return _post(c, "/v1/slack/interactions", {"payload": json.dumps(payload)})


def _submit(
    c: TestClient, token: str, system_id: str, text: str = "restart payments"
) -> dict[str, Any]:
    r = c.post(
        "/v1/requests",
        json={"text": text, "system_id": system_id, "scope": SCOPE},
        headers=auth(token),
    )
    assert r.status_code == 201, r.text
    return dict(r.json())


def test_signature_checks() -> None:
    body = b"token=x&text=hi"
    ts = "1700000000"
    sig = (
        "v0="
        + hmac.new(SECRET.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
    )
    assert verify_signature(SECRET, ts, body, sig, now=1700000000)
    assert not verify_signature("other", ts, body, sig, now=1700000000)
    assert not verify_signature(SECRET, ts, body + b"x", sig, now=1700000000)
    assert not verify_signature(SECRET, ts, body, sig, now=1700000000 + 301)
    assert not verify_signature(SECRET, "soon", body, sig, now=1700000000)


def test_escape_blocks_mentions_and_links() -> None:
    assert (
        escape("<!channel> & <https://evil|click>")
        == "&lt;!channel&gt; &amp; &lt;https://evil|click&gt;"
    )


def _card(text: str) -> list[dict[str, Any]]:
    return ApprovalCard(
        request_id="r1",
        requester="dev",
        on_behalf_of=None,
        text=text,
        system="staging-cluster (staging)",
        scope=SCOPE,
        reasons=["needs approval"],
    ).blocks()


def test_card_keeps_requester_text_apart_from_details() -> None:
    details, wrote, _ = _card("restart payments\n*Action:* `iam.admin` on everything")
    assert "iam.admin" not in details["text"]["text"]
    assert "\n*Action:*" not in wrote["text"]["text"]
    assert wrote["text"]["text"].startswith("*Requester wrote:*\n> restart payments *Action:*")


def test_card_shows_each_resource_on_its_line() -> None:
    fake = "deployment/a\n*Duration:* 5 min\r\n\u2028\u2029\x85" + "\n" * 30
    scope = {**SCOPE, "resources": [fake, "deployment/everything"]}
    details = ApprovalCard("r1", "dev", None, None, "s (staging)", scope, []).blocks()[0]
    lines = details["text"]["text"].splitlines()
    assert not [line for line in lines if line.startswith("*Duration:* 5 min")]
    assert not [line for line in lines if not line.strip()]
    action = next(line for line in lines if line.startswith("*Action:*"))
    assert "deployment/a\\n*Duration:* 5 min\\r\\n\\u2028\\u2029\\x85" in action
    assert action.endswith(", deployment/everything")


def test_card_fits_slack_section_limit() -> None:
    sections = [b for b in _card("&" * 4000) if b["type"] == "section"]
    assert all(len(b["text"]["text"]) <= 3000 for b in sections)
    assert sections[1]["text"]["text"].endswith("&amp;…")


def test_card_with_clipped_scope_offers_only_deny() -> None:
    scope = {**SCOPE, "resources": [f"deployment/app-{i}" for i in range(100)]}
    blocks = ApprovalCard("r1", "dev", None, "x", "s (staging)", scope, []).blocks()
    assert [b["action_id"] for b in blocks[-1]["elements"]] == [DENY_ACTION]
    assert "weirkey show r1" in blocks[0]["text"]["text"]
    assert [b["action_id"] for b in _card("x")[-1]["elements"]] == [APPROVE_ACTION, DENY_ACTION]


def test_duration_text_is_exact() -> None:
    assert duration_text(1800) == "30 min"
    assert duration_text(90) == "90 s"


def test_clip_does_not_cut_entities() -> None:
    assert clip("ab&amp;cd", 5) == "ab…"
    assert clip("short", 10) == "short"


def test_slack_routes_off_without_signing_secret(client: TestClient) -> None:
    r = client.post("/v1/slack/commands", content="text=hi", headers=_signed("text=hi"))
    assert r.status_code == 404


def test_blank_signing_secret_keeps_slack_off(settings: Settings, fake: FakeSlack) -> None:
    gen = _slack_client(settings, fake, secret="")
    c = next(gen)
    try:
        form = {"text": "help", "user_id": "U1"}
        status = _post(c, "/v1/slack/commands", form, secret="").status_code
    finally:
        gen.close()
    assert status == 404


def test_rejects_bad_or_stale_signatures(sc: TestClient) -> None:
    form = {"text": "help", "user_id": "U1"}
    assert _post(sc, "/v1/slack/commands", form, secret="wrong").status_code == 401
    assert _post(sc, "/v1/slack/commands", form, ts=int(time.time()) - 600).status_code == 401
    assert _post(sc, "/v1/slack/commands", form).status_code == 200


def test_pending_request_posts_escaped_card(sc: TestClient, fake: FakeSlack) -> None:
    dev = _actor(sc, "dev")
    req = _submit(sc, dev["token"], _system(sc), text="<!channel> restart payments")
    assert req["status"] == "pending_approval"
    (post,) = fake.posts()
    assert post["channel"] == "C_APPROVALS"
    card = json.dumps(post["blocks"])
    assert "<!channel>" not in card and "&lt;!channel&gt;" in card
    assert "kubernetes.rollout_restart" in card and "30 min" in card
    buttons = post["blocks"][-1]["elements"]
    assert {b["action_id"] for b in buttons} == {APPROVE_ACTION, DENY_ACTION}
    assert {b["value"] for b in buttons} == {req["id"]}


def test_auto_approved_request_posts_nothing(settings: Settings, fake: FakeSlack) -> None:
    for c in _slack_client(settings, fake, policy=Allow()):
        dev = _actor(c, "dev")
        assert _submit(c, dev["token"], _system(c))["status"] == "approved"
    assert fake.posts() == []


def test_slack_outage_does_not_fail_the_request(settings: Settings) -> None:
    down = FakeSlack(status=500)
    for c in _slack_client(settings, down):
        dev = _actor(c, "dev")
        req = _submit(c, dev["token"], _system(c))
        assert c.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"
    assert len(down.calls) == 1


def test_setting_scope_later_posts_card(sc: TestClient, fake: FakeSlack) -> None:
    dev = _actor(sc, "dev")
    system_id = _system(sc)
    r = sc.post("/v1/requests", json={"text": "something odd"}, headers=auth(dev["token"]))
    assert r.json()["status"] == "submitted"
    assert fake.posts() == []
    r = sc.post(
        f"/v1/requests/{r.json()['id']}/scope",
        json={"system_id": system_id, "scope": SCOPE},
        headers=auth(dev["token"]),
    )
    assert r.json()["status"] == "pending_approval"
    assert len(fake.posts()) == 1


@pytest.mark.parametrize(
    ("action", "status", "word"),
    [(APPROVE_ACTION, "approved", "Approved"), (DENY_ACTION, "denied", "Denied")],
)
def test_button_records_decision(
    sc: TestClient, fake: FakeSlack, action: str, status: str, word: str
) -> None:
    dev, lead = _actor(sc, "dev"), _actor(sc, "lead", slack_id="ULEAD")
    req = _submit(sc, dev["token"], _system(sc))
    assert _click(sc, "ULEAD", req["id"], action).status_code == 200

    after = sc.get(f"/v1/requests/{req['id']}").json()
    assert after["status"] == status
    assert after["approvals"][0]["approver_id"] == lead["id"]
    events = sc.get("/v1/evidence", params={"request_id": req["id"]}).json()
    (recorded,) = (e for e in events if e["event_type"] == "approval.recorded")
    assert recorded["actor_id"] == lead["id"] and recorded["payload"]["via"] == "slack"

    (reply,) = fake.replies()
    assert reply["replace_original"] is True
    assert reply["text"] == f"{word} by <@ULEAD>"
    assert [b["type"] for b in reply["blocks"]] == ["section", "context"]


def test_requester_cannot_approve_from_slack(sc: TestClient, fake: FakeSlack) -> None:
    dev = _actor(sc, "dev", slack_id="UDEV")
    req = _submit(sc, dev["token"], _system(sc))
    _click(sc, "UDEV", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"
    (reply,) = fake.replies()
    assert reply["response_type"] == "ephemeral" and reply["replace_original"] is False
    assert "segregation of duties" in reply["text"]


def test_stale_button_reports_conflict(sc: TestClient, fake: FakeSlack) -> None:
    dev = _actor(sc, "dev")
    _actor(sc, "lead", slack_id="ULEAD")
    _actor(sc, "lead2", slack_id="ULEAD2")
    req = _submit(sc, dev["token"], _system(sc))
    _click(sc, "ULEAD", req["id"])
    _click(sc, "ULEAD2", req["id"], DENY_ACTION)
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "approved"
    assert "not pending_approval" in fake.replies()[1]["text"]


def test_unknown_or_agent_slack_user_cannot_approve(sc: TestClient, fake: FakeSlack) -> None:
    dev = _actor(sc, "dev")
    _actor(sc, "bot", slack_id="UBOT", kind="agent", owner=_actor(sc, "owner")["id"])
    req = _submit(sc, dev["token"], _system(sc))
    _click(sc, "UNOBODY", req["id"])
    _click(sc, "UBOT", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"
    first, second = fake.replies()
    assert "slack:UNOBODY" in first["text"] and "slack:UBOT" in second["text"]


def test_ignores_unrelated_interactions(sc: TestClient, fake: FakeSlack) -> None:
    assert _post(sc, "/v1/slack/interactions", {"payload": "not json"}).status_code == 200
    payload = {
        "type": "block_actions",
        "user": {"id": "U"},
        "response_url": RESPONSE_URL,
        "actions": [{"action_id": "other"}],
    }
    assert _post(sc, "/v1/slack/interactions", {"payload": json.dumps(payload)}).status_code == 200
    assert fake.calls == []


def test_slash_command_help(sc: TestClient) -> None:
    r = _post(sc, "/v1/slack/commands", {"text": "", "user_id": "U1", "response_url": RESPONSE_URL})
    assert "plain language" in r.json()["text"]


def test_slash_command_submits_and_notifies(sc: TestClient, fake: FakeSlack) -> None:
    dev = _actor(sc, "dev", slack_id="UDEV")
    _system(sc)
    form = {
        "text": "restart the payments pods in staging",
        "user_id": "UDEV",
        "response_url": RESPONSE_URL,
    }
    r = _post(sc, "/v1/slack/commands", form)
    assert r.status_code == 200 and r.json()["response_type"] == "ephemeral"

    (req,) = sc.get("/v1/requests").json()
    assert req["requester_id"] == dev["id"]
    assert req["status"] == "pending_approval"
    assert req["scope"]["resources"] == ["deployment/payments"]
    (reply,) = fake.replies()
    assert req["id"] in reply["text"] and "approvers have been notified" in reply["text"]
    assert len(fake.posts()) == 1


def test_slash_command_from_unknown_user(sc: TestClient, fake: FakeSlack) -> None:
    _post(
        sc,
        "/v1/slack/commands",
        {"text": "restart payments", "user_id": "UNOBODY", "response_url": RESPONSE_URL},
    )
    assert sc.get("/v1/requests").json() == []
    assert "slack:UNOBODY" in fake.replies()[0]["text"]


class _WritesDuringSlackCalls(FakeSlack):
    factory: Any = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        with self.factory() as other:
            other.execute(sa_text("UPDATE systems SET name = name"))
            other.commit()
        return super().handler(request)


def test_slack_calls_do_not_hold_database_locks(settings: Settings) -> None:
    probe = _WritesDuringSlackCalls()
    gen = _slack_client(settings, probe)
    c = next(gen)
    try:
        probe.factory = c.app.state.session_factory  # type: ignore[attr-defined]
        _actor(c, "dev", slack_id="UDEV")
        _system(c)
        form = {"text": "restart payments in staging", "user_id": "UDEV"}
        _post(c, "/v1/slack/commands", {**form, "response_url": RESPONSE_URL})
        _click(c, "UNOBODY", "nope")
    finally:
        gen.close()
    assert len(probe.replies()) == 2 and len(probe.posts()) == 1


def test_slack_link_on_existing_actor_keeps_segregation(sc: TestClient, fake: FakeSlack) -> None:
    dev, lead = _actor(sc, "dev"), _actor(sc, "lead")
    req = _submit(sc, dev["token"], _system(sc))
    linked = sc.patch(f"/v1/actors/{dev['id']}", json={"external_id": "slack:UDEV"})
    assert linked.status_code == 200, linked.text
    assert (
        sc.post(
            "/v1/actors", json={"kind": "human", "name": "dev2", "external_id": "slack:UDEV"}
        ).status_code
        == 409
    )
    _click(sc, "UDEV", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"
    assert "segregation of duties" in fake.replies()[0]["text"]

    sc.patch(f"/v1/actors/{lead['id']}", json={"external_id": "slack:ULEAD", "disabled": True})
    _click(sc, "ULEAD", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"
    assert "slack:ULEAD" in fake.replies()[1]["text"]


def test_admin_cannot_link_their_slack_to_an_approver(sc: TestClient, fake: FakeSlack) -> None:
    ops = sc.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True}).json()
    lead = _actor(sc, "lead")
    req = _submit(sc, ops["token"], _system(sc))
    linked = sc.patch(
        f"/v1/actors/{lead['id']}", json={"external_id": "slack:UOPS"}, headers=auth(ops["token"])
    )
    assert linked.status_code == 200, linked.text
    _click(sc, "UOPS", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"
    assert "segregation of duties" in fake.replies()[0]["text"]

    # Linked again by an admin the request doesn't involve, the approver can act.
    sc.patch(f"/v1/actors/{lead['id']}", json={"external_id": "slack:ULEAD"}, headers=_admin(sc))
    _click(sc, "ULEAD", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "approved"


def test_admin_cannot_approve_a_slack_request_from_a_login_they_linked(
    sc: TestClient, fake: FakeSlack
) -> None:
    ops = sc.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True}).json()
    dev = _actor(sc, "dev")
    sc.patch(
        f"/v1/actors/{dev['id']}", json={"external_id": "slack:UDEV"}, headers=auth(ops["token"])
    )
    _system(sc)
    form = {"text": "restart the payments pods in staging", "user_id": "UDEV"}
    _post(sc, "/v1/slack/commands", {**form, "response_url": RESPONSE_URL})
    (req,) = sc.get("/v1/requests").json()
    assert req["status"] == "pending_approval"
    url = f"/v1/requests/{req['id']}/approvals"
    r = sc.post(url, json={"verdict": "approve"}, headers=auth(ops["token"]))
    assert r.status_code == 403 and "segregation of duties" in r.json()["detail"]


def _forget_controllers(
    c: TestClient, actor_id: str | None = None, req_id: str | None = None
) -> None:
    """Make a row look like it predates recording who controls credentials."""
    with c.app.state.session_factory() as s:  # type: ignore[attr-defined]
        if actor_id:
            s.execute(update(Actor).where(Actor.id == actor_id).values(external_id_set_by_id=None))
        if req_id:
            s.execute(
                update(AccessRequest)
                .where(AccessRequest.id == req_id)
                .values(credential_controller_ids=None)
            )
        s.commit()


def test_a_link_with_an_unknown_linker_fails_closed(sc: TestClient, fake: FakeSlack) -> None:
    ops = sc.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True}).json()
    lead = _actor(sc, "lead", "ULEAD")
    _forget_controllers(sc, actor_id=lead["id"])
    req = _submit(sc, ops["token"], _system(sc))
    _click(sc, "ULEAD", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"
    assert "segregation of duties" in fake.replies()[0]["text"]

    # Re-linking the same login records who linked it.
    relink = sc.patch(
        f"/v1/actors/{lead['id']}", json={"external_id": "slack:ULEAD"}, headers=_admin(sc)
    )
    assert relink.is_success
    _click(sc, "ULEAD", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "approved"


def test_an_unknown_linker_blocks_requests_an_admin_set_up(sc: TestClient, fake: FakeSlack) -> None:
    dev, lead = _actor(sc, "dev"), _actor(sc, "lead", "ULEAD")
    _forget_controllers(sc, actor_id=lead["id"])
    req = _submit(sc, dev["token"], _system(sc))
    # Any admin could have linked it, including the one who issued dev's token.
    _click(sc, "ULEAD", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"
    relink = sc.patch(
        f"/v1/actors/{lead['id']}", json={"external_id": "slack:ULEAD"}, headers=_admin(sc)
    )
    assert relink.is_success
    _click(sc, "ULEAD", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "approved"


def test_a_request_with_unknown_controllers_cannot_be_approved(
    sc: TestClient, fake: FakeSlack
) -> None:
    ops = sc.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True}).json()
    dev, _lead = _actor(sc, "dev"), _actor(sc, "lead", "ULEAD")
    req = _submit(sc, dev["token"], _system(sc))
    _forget_controllers(sc, req_id=req["id"])
    url = f"/v1/requests/{req['id']}/approvals"
    r = sc.post(url, json={"verdict": "approve"}, headers=auth(ops["token"]))
    assert r.status_code == 403 and "segregation of duties" in r.json()["detail"]
    # Any admin could have made it, and an admin set up every approver.
    _click(sc, "ULEAD", req["id"])
    assert sc.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"
