import json
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import auth
from weirkey_server.api.app import create_app
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import RUN_GRACE, Credential, Grant, sweep
from weirkey_server.models import AccessRequest, Approval, RequestStatus, utcnow

SECRET = "token-that-must-never-be-stored"


class FakeExecutor:
    def __init__(self) -> None:
        self.issued: list[dict[str, Any]] = []
        self.revoked: list[dict[str, Any]] = []
        self.fail_issue = False
        self.fail_revoke = False
        self.during_issue: Any = None
        self.during_revoke: Any = None
        self.ran: list[dict[str, Any]] = []
        self.fail_run = False
        self.during_run: Any = None

    def plan(self, grant: Grant) -> dict[str, Any]:
        # Restart stands in for a credential action, scale for one Weirkey runs itself.
        if grant.scope["action"] == "kubernetes.scale":
            return {"executor": "fake", "mode": "run", "deployments": ["payments"]}
        if grant.scope["action"] != "kubernetes.rollout_restart":
            raise InvalidInputError(f"unsupported {grant.scope['action']}")
        return {"executor": "fake", "name": f"weirkey-{grant.request_id}"}

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        self.grant = grant
        if self.during_run:
            self.during_run()
        if self.fail_run:
            raise ExecutorError("cluster said no")
        self.ran.append(plan)
        return {"deployments": {"payments": {"replicas": 3}}}

    def issue(self, grant: Grant, plan: dict[str, Any]) -> Credential:
        if self.during_issue:
            self.during_issue()
        if self.fail_issue:
            raise ExecutorError("cluster said no")
        self.issued.append(plan)
        return Credential(
            kind="kubeconfig",
            secret=SECRET,
            expires_at=grant.expires_at,
            resources=("pod/payments-1",),
        )

    def revoke(self, plan: dict[str, Any]) -> None:
        if plan.get("mode") == "run":
            return
        if self.during_revoke:
            self.during_revoke()
        if self.fail_revoke:
            raise ExecutorError("cluster unreachable")
        self.revoked.append(plan)


@pytest.fixture
def fake(app) -> FakeExecutor:  # type: ignore[no-untyped-def]
    executor = FakeExecutor()
    app.state.executors = {"kubernetes": executor}
    return executor


@pytest.fixture
def approved(client: TestClient, make_actor, staging):  # type: ignore[no-untyped-def]
    def _make(action: str = "kubernetes.rollout_restart", system: dict | None = None):  # type: ignore[no-untyped-def,type-arg]
        dev, lead = make_actor("dev"), make_actor("lead")
        scope = {"action": action, "resources": ["deployment/payments"], "duration_seconds": 900}
        r = client.post(
            "/v1/requests",
            json={"system_id": (system or staging)["id"], "scope": scope},
            headers=auth(dev["token"]),
        )
        assert r.status_code == 201, r.text
        rid = r.json()["id"]
        r = client.post(
            f"/v1/requests/{rid}/approvals",
            json={"verdict": "approve"},
            headers=auth(lead["token"]),
        )
        assert r.json()["status"] == "approved", r.text
        return rid, dev, lead

    return _make


def _status(client: TestClient, rid: str) -> str:
    return str(client.get(f"/v1/requests/{rid}").json()["status"])


def _events(client: TestClient, rid: str) -> list[dict[str, Any]]:
    return list(client.get("/v1/evidence", params={"request_id": rid}).json())


def test_requester_collects_credentials_once(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved()
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["kubeconfig"] == SECRET
    assert body["kind"] == "kubeconfig"
    assert body["resources"] == ["pod/payments-1"]
    assert body["request"]["status"] == "executing"
    assert body["request"]["execution"]["name"] == f"weirkey-{rid}"
    assert body["request"]["execution"]["credential_expires_at"]
    assert fake.issued == [{"executor": "fake", "name": f"weirkey-{rid}"}]

    events = _events(client, rid)
    assert [e["event_type"] for e in events][-2:] == ["request.status_changed", "credential.issued"]
    assert events[-1]["payload"]["resources"] == ["pod/payments-1"]
    assert SECRET not in json.dumps(events)
    assert SECRET not in json.dumps(client.get(f"/v1/requests/{rid}").json())

    again = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert again.status_code == 409


def test_only_the_requester_collects(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, _, lead = approved()
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(lead["token"]))
    assert r.status_code == 403
    assert client.post(f"/v1/requests/{rid}/credentials").status_code == 403  # admin too
    assert _status(client, rid) == "approved"


def test_agent_and_its_owner_can_collect(client, fake, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    owner, lead = make_actor("owner"), make_actor("lead")
    bot = make_actor("bot", kind="agent", owner_id=owner["id"])
    scope = {
        "action": "kubernetes.rollout_restart",
        "resources": ["deployment/payments"],
        "duration_seconds": 900,
    }
    rids = []
    for _ in range(2):
        r = client.post(
            "/v1/requests",
            json={"system_id": staging["id"], "scope": scope},
            headers=auth(bot["token"]),
        )
        rid = r.json()["id"]
        client.post(
            f"/v1/requests/{rid}/approvals",
            json={"verdict": "approve"},
            headers=auth(lead["token"]),
        )
        rids.append(rid)
    for rid, who in zip(rids, (bot, owner), strict=True):
        r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(who["token"]))
        assert r.status_code == 201, r.text


def test_agent_of_a_disabled_owner_cannot_collect(client, fake, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    owner, lead = make_actor("owner"), make_actor("lead")
    bot = make_actor("bot", kind="agent", owner_id=owner["id"])
    scope = {"action": "kubernetes.rollout_restart", "resources": ["d/x"], "duration_seconds": 60}
    r = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": scope},
        headers=auth(bot["token"]),
    )
    rid = r.json()["id"]
    client.post(
        f"/v1/requests/{rid}/approvals", json={"verdict": "approve"}, headers=auth(lead["token"])
    )
    assert client.patch(f"/v1/actors/{owner['id']}", json={"disabled": True}).status_code == 200
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(bot["token"]))
    assert r.status_code == 401
    assert fake.issued == []
    assert _status(client, rid) == "approved"


def test_credentials_need_an_approved_request(client, fake, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    scope = {"action": "kubernetes.rollout_restart", "resources": ["d/x"], "duration_seconds": 60}
    r = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": scope},
        headers=auth(dev["token"]),
    )
    rid = r.json()["id"]
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 409
    assert "pending_approval" in r.json()["detail"]


def test_lapsed_approval_cannot_collect(client, fake, approved, session) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved()
    session.get(AccessRequest, rid).expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 409
    assert _status(client, rid) == "expired"
    assert fake.issued == []


@pytest.mark.parametrize("kind", ["terraform", "other"])
def test_no_executor_for_system_kind(client, fake, approved, kind) -> None:  # type: ignore[no-untyped-def]
    # Registered while its connector was enabled, then the connector was turned off.
    client.app.state.executors[kind] = fake
    tf = client.post("/v1/systems", json={"name": "tf", "kind": kind, "environment": "staging"})
    del client.app.state.executors[kind]
    rid, dev, _ = approved(system=tf.json())
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 422
    assert r.json()["detail"] == f"no connector for systems of kind {kind!r} is enabled here"
    assert _status(client, rid) == "approved"


def test_startup_refused_while_requests_run_on_a_disabled_connector(  # type: ignore[no-untyped-def]
    client, fake, approved, settings
) -> None:
    rid, dev, _ = approved()
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 201, r.text
    assert _status(client, rid) == "executing"
    off = create_app(settings.model_copy(update={"connectors": "terraform"}))
    with pytest.raises(RuntimeError, match=rf"requests {rid} .*\(kubernetes\)"), TestClient(off):
        pass
    with TestClient(create_app(settings.model_copy(update={"connectors": "kubernetes"}))):
        pass
    with client.app.state.session_factory() as session:
        req = session.get(AccessRequest, rid)
        req.expires_at = utcnow() - timedelta(seconds=1)
        session.commit()
    # Past expires_at the token may still work until the sweeper revokes it.
    with pytest.raises(RuntimeError, match=rid), TestClient(off):
        pass
    assert client.post(f"/v1/requests/{rid}/cancel", headers=auth(dev["token"])).status_code == 200
    with TestClient(off):
        pass


def test_startup_refused_while_cleanup_is_pending_on_a_disabled_connector(  # type: ignore[no-untyped-def]
    client, fake, approved, settings, app
) -> None:
    rid, dev, _ = approved()
    fake.fail_issue = fake.fail_revoke = True
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 502
    assert _status(client, rid) == "failed"
    off = create_app(settings.model_copy(update={"connectors": "terraform"}))
    with pytest.raises(RuntimeError, match=rid), TestClient(off):
        pass
    fake.fail_revoke = False
    sweep(app.state.session_factory, app.state.executors)
    with TestClient(off):
        pass


def test_unsupported_action_leaves_request_approved(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved(action="kubernetes.exec")
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 422
    assert _status(client, rid) == "approved"


def test_executor_failure_marks_request_failed(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    fake.fail_issue = True
    rid, dev, _ = approved()
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 502
    assert "cluster said no" in r.json()["detail"]
    assert _status(client, rid) == "failed"
    last = _events(client, rid)[-1]
    assert last["payload"]["to"] == "failed"
    assert last["payload"]["error"] == "cluster said no"


def test_failed_cleanup_is_retried_by_the_sweeper(client, fake, approved, app) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved()
    fake.fail_issue = fake.fail_revoke = True
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 502
    assert _status(client, rid) == "failed"
    sweep(app.state.session_factory, app.state.executors)
    assert fake.revoked == []

    fake.fail_revoke = False
    sweep(app.state.session_factory, app.state.executors)
    assert fake.revoked == [{"executor": "fake", "name": f"weirkey-{rid}"}]
    assert client.get(f"/v1/requests/{rid}").json()["execution"] == fake.revoked[0]
    sweep(app.state.session_factory, app.state.executors)
    assert len(fake.revoked) == 1
    assert _events(client, rid)[-1]["event_type"] == "credential.revoked"


def test_cancel_during_issue_revokes(client, fake, approved, app) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved()

    def cancel_elsewhere() -> None:
        with app.state.session_factory() as other:
            other.get(AccessRequest, rid).status = RequestStatus.CANCELLED
            other.commit()

    fake.during_issue = cancel_elsewhere
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 409
    assert SECRET not in r.text
    assert fake.revoked == [{"executor": "fake", "name": f"weirkey-{rid}"}]


def test_cancel_racing_issue_revokes_again(client, fake, approved, app, session) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved()
    plan = {"executor": "fake", "name": f"weirkey-{rid}"}
    req = session.get(AccessRequest, rid)
    req.status, req.execution = RequestStatus.EXECUTING, plan
    session.commit()

    def issue_finishes_elsewhere() -> None:
        fake.during_revoke = None
        with app.state.session_factory() as other:
            other.get(AccessRequest, rid).execution = {**plan, "credential_expires_at": "x"}
            other.commit()

    fake.during_revoke = issue_finishes_elsewhere
    r = client.post(f"/v1/requests/{rid}/cancel", headers=auth(dev["token"]))
    assert r.status_code == 200, r.text
    assert len(fake.revoked) == 2
    assert fake.revoked[1]["credential_expires_at"] == "x"


def test_cancel_while_executing_revokes(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved()
    client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    r = client.post(f"/v1/requests/{rid}/cancel", headers=auth(dev["token"]))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert len(fake.revoked) == 1
    types = [e["event_type"] for e in _events(client, rid)]
    assert types[-2:] == ["credential.revoked", "request.status_changed"]


def test_failed_revoke_keeps_request_executing(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, dev, lead = approved()
    client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert client.post(f"/v1/requests/{rid}/cancel", headers=auth(lead["token"])).status_code == 403
    fake.fail_revoke = True
    r = client.post(f"/v1/requests/{rid}/cancel", headers=auth(dev["token"]))
    assert r.status_code == 502
    assert _status(client, rid) == "executing"


def test_sweep_ends_access_and_expires_approvals(client, fake, approved, app, session) -> None:  # type: ignore[no-untyped-def]
    live, dev, _ = approved()
    client.post(f"/v1/requests/{live}/credentials", headers=auth(dev["token"]))
    idle, _, _ = approved()
    current, dev2, _ = approved()
    client.post(f"/v1/requests/{current}/credentials", headers=auth(dev2["token"]))
    for rid in (live, idle):
        session.get(AccessRequest, rid).expires_at = utcnow() - timedelta(seconds=1)
    session.commit()

    fake.fail_revoke = True
    sweep(app.state.session_factory, app.state.executors)
    assert _status(client, live) == "executing"
    assert _status(client, idle) == "expired"

    fake.fail_revoke = False
    sweep(app.state.session_factory, app.state.executors)
    assert _status(client, live) == "completed"
    assert _status(client, current) == "executing"
    assert [p["name"] for p in fake.revoked] == [f"weirkey-{live}"]
    revoked = [e for e in _events(client, live) if e["event_type"] == "credential.revoked"]
    assert revoked[0]["payload"] == {"reason": "access window ended"}
    assert client.get("/v1/evidence/verify").json()["valid"]


def test_execute_makes_the_change_and_completes(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved("kubernetes.scale")
    r = client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "completed"
    assert body["execution"]["result"] == {"deployments": {"payments": {"replicas": 3}}}
    assert fake.ran == [{"executor": "fake", "mode": "run", "deployments": ["payments"]}]
    assert fake.issued == []
    events = _events(client, rid)
    executed = [e for e in events if e["event_type"] == "action.executed"]
    assert [e["payload"]["deployments"] for e in executed] == [{"payments": {"replicas": 3}}]
    assert events[-1]["payload"]["to"] == "completed"
    assert client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"])).status_code == 409


def test_actions_weirkey_runs_get_no_credentials(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved("kubernetes.scale")
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 409
    assert f"/v1/requests/{rid}/execute" in r.json()["detail"]
    assert _status(client, rid) == "approved"
    assert fake.issued == []


def test_credential_actions_are_not_executed(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved()
    r = client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))
    assert r.status_code == 409
    assert "collect credentials" in r.json()["detail"]
    assert _status(client, rid) == "approved"


def test_only_the_requester_executes(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, _, lead = approved("kubernetes.scale")
    r = client.post(f"/v1/requests/{rid}/execute", headers=auth(lead["token"]))
    assert r.status_code == 403
    assert client.post(f"/v1/requests/{rid}/execute").status_code == 403  # admin too
    assert fake.ran == []


def test_failed_execute_marks_request_failed(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    fake.fail_run = True
    rid, dev, _ = approved("kubernetes.scale")
    r = client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))
    assert r.status_code == 502
    assert _status(client, rid) == "failed"
    assert _events(client, rid)[-1]["payload"]["error"] == "cluster said no"


def test_change_made_after_cancel_is_still_recorded(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved("kubernetes.scale")

    def cancel() -> None:
        r = client.post(f"/v1/requests/{rid}/cancel", headers=auth(dev["token"]))
        assert r.json()["status"] == "cancelled", r.text

    fake.during_run = cancel
    r = client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))
    assert r.json()["status"] == "cancelled"
    assert "action.executed" in [e["event_type"] for e in _events(client, rid)]


def test_executor_sees_a_cancel_made_while_it_runs(client, fake, approved) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved("kubernetes.scale")
    seen: list[bool] = []

    def cancel() -> None:
        seen.append(fake.grant.cancelled())
        client.post(f"/v1/requests/{rid}/cancel", headers=auth(dev["token"]))
        seen.append(fake.grant.cancelled())

    fake.during_run = cancel
    client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))
    assert seen == [False, True]


def test_interrupted_run_is_not_marked_completed(client, fake, approved, app, session) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved("kubernetes.scale")

    def crash() -> None:
        raise RuntimeError("server stopped")

    fake.during_run = crash
    with pytest.raises(RuntimeError):
        client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))
    assert _status(client, rid) == "executing"
    session.get(AccessRequest, rid).expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    sweep(app.state.session_factory, app.state.executors)
    assert _status(client, rid) == "executing"  # may still be finishing

    session.get(AccessRequest, rid).expires_at = utcnow() - RUN_GRACE - timedelta(seconds=1)
    session.commit()
    sweep(app.state.session_factory, app.state.executors)
    assert _status(client, rid) == "failed"
    types = [e["event_type"] for e in _events(client, rid)]
    assert "action.unconfirmed" in types
    assert "credential.revoked" not in types
    assert "action.executed" not in types


def test_change_finishing_after_window_is_completed(client, fake, approved, app, session) -> None:  # type: ignore[no-untyped-def]
    rid, dev, _ = approved("kubernetes.scale")

    def window_ends() -> None:
        session.get(AccessRequest, rid).expires_at = utcnow() - timedelta(seconds=1)
        session.commit()
        sweep(app.state.session_factory, app.state.executors)

    fake.during_run = window_ends
    r = client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))
    assert r.json()["status"] == "completed", r.text


@pytest.mark.parametrize(
    ("action", "path", "ok"),
    [
        ("kubernetes.rollout_restart", "credentials", 201),
        ("kubernetes.scale", "execute", 200),
    ],
)
def test_an_approver_cannot_collect_or_run_with_a_token_they_minted_for_the_requester(  # type: ignore[no-untyped-def]
    client, fake, staging, action, path, ok
) -> None:
    def admin(name: str) -> dict:  # type: ignore[type-arg]
        return client.post(  # type: ignore[no-any-return]
            "/v1/actors", json={"kind": "human", "name": name, "is_admin": True}
        ).json()

    # Admin A sets dev up (and issues dev's token); admin B approves.
    a, b = admin("a"), admin("b")
    dev = client.post(
        "/v1/actors", json={"kind": "human", "name": "dev"}, headers=auth(a["token"])
    ).json()
    scope = {"action": action, "resources": ["deployment/payments"], "duration_seconds": 900}
    body = {"system_id": staging["id"], "scope": scope}
    rid = client.post("/v1/requests", json=body, headers=auth(dev["token"])).json()["id"]
    r = client.post(
        f"/v1/requests/{rid}/approvals", json={"verdict": "approve"}, headers=auth(b["token"])
    )
    assert r.json()["status"] == "approved", r.text
    minted = client.post(f"/v1/actors/{dev['id']}/tokens", headers=auth(b["token"])).json()

    r = client.post(f"/v1/requests/{rid}/{path}", headers=auth(minted["token"]))
    assert r.status_code == 403, r.text
    assert "segregation of duties" in r.json()["detail"]
    assert fake.issued == [] and fake.ran == []
    assert _status(client, rid) == "approved"

    r = client.post(f"/v1/requests/{rid}/{path}", headers=auth(dev["token"]))
    assert r.status_code == ok, r.text
    event = "credential.issued" if path == "credentials" else "action.executed"
    payload = next(e for e in _events(client, rid) if e["event_type"] == event)["payload"]
    assert payload["token_issued_by_id"] == a["id"]
    assert payload["token_id"]


def test_an_admin_who_issued_the_approvers_token_cannot_collect_with_one_for_the_requester(  # type: ignore[no-untyped-def]
    client, fake, make_actor, staging
) -> None:
    dev, lead = make_actor("dev"), make_actor("lead")
    m = client.post("/v1/actors", json={"kind": "human", "name": "m", "is_admin": True}).json()
    scope = {
        "action": "kubernetes.rollout_restart",
        "resources": ["deployment/payments"],
        "duration_seconds": 900,
    }
    body = {"system_id": staging["id"], "scope": scope}
    rid = client.post("/v1/requests", json=body, headers=auth(dev["token"])).json()["id"]
    # M approves as lead, with a token M issued for lead.
    for_lead = client.post(f"/v1/actors/{lead['id']}/tokens", headers=auth(m["token"])).json()
    r = client.post(
        f"/v1/requests/{rid}/approvals",
        json={"verdict": "approve"},
        headers=auth(for_lead["token"]),
    )
    assert r.json()["status"] == "approved", r.text
    for_dev = client.post(f"/v1/actors/{dev['id']}/tokens", headers=auth(m["token"])).json()

    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(for_dev["token"]))
    assert r.status_code == 403 and "segregation of duties" in r.json()["detail"]
    assert fake.issued == []
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 201, r.text


def _approved_with_an_old_token_from_the_requesters_admin(client, make_actor, staging, action):  # type: ignore[no-untyped-def]
    """Admin A set dev up and once issued lead a token, since revoked. lead approves with a
    token from their own admin, which A doesn't control."""
    a = client.post("/v1/actors", json={"kind": "human", "name": "a", "is_admin": True}).json()
    dev = client.post(
        "/v1/actors", json={"kind": "human", "name": "dev"}, headers=auth(a["token"])
    ).json()
    lead = make_actor("lead")
    client.post(f"/v1/actors/{lead['id']}/tokens", headers=auth(a["token"]))
    lead_admin = client.post(
        "/v1/actors", json={"kind": "human", "name": "lead-admin-2", "is_admin": True}
    ).json()
    r = client.delete(f"/v1/actors/{lead['id']}/tokens", headers=auth(lead_admin["token"]))
    assert r.status_code == 200, r.text
    for_lead = client.post(
        f"/v1/actors/{lead['id']}/tokens", headers=auth(lead_admin["token"])
    ).json()
    scope = {"action": action, "resources": ["deployment/payments"], "duration_seconds": 900}
    body = {"system_id": staging["id"], "scope": scope}
    rid = client.post("/v1/requests", json=body, headers=auth(dev["token"])).json()["id"]
    r = client.post(
        f"/v1/requests/{rid}/approvals",
        json={"verdict": "approve"},
        headers=auth(for_lead["token"]),
    )
    assert r.json()["status"] == "approved", r.text
    return dev, rid


@pytest.mark.parametrize(
    ("action", "path", "ok"),
    [
        ("kubernetes.rollout_restart", "credentials", 201),
        ("kubernetes.scale", "execute", 200),
    ],
)
def test_a_token_from_whoever_issued_an_approver_an_unused_token_still_collects_and_runs(  # type: ignore[no-untyped-def]
    client, fake, make_actor, staging, action, path, ok
) -> None:
    dev, rid = _approved_with_an_old_token_from_the_requesters_admin(
        client, make_actor, staging, action
    )
    r = client.post(f"/v1/requests/{rid}/{path}", headers=auth(dev["token"]))
    assert r.status_code == ok, r.text


def test_an_approval_recorded_before_its_credential_was_is_checked_against_every_issuer(  # type: ignore[no-untyped-def]
    client, fake, make_actor, staging
) -> None:
    dev, rid = _approved_with_an_old_token_from_the_requesters_admin(
        client, make_actor, staging, "kubernetes.rollout_restart"
    )
    with client.app.state.session_factory() as session:
        approval = session.query(Approval).filter_by(request_id=rid).one()
        approval.credential_controller_ids = None
        session.commit()
    r = client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"]))
    assert r.status_code == 403 and "segregation of duties" in r.json()["detail"]
    assert fake.issued == []
