from fastapi.testclient import TestClient

from tests.conftest import auth

SCOPE = {
    "action": "kubernetes.rollout_restart",
    "resources": ["deployment/payments"],
    "duration_seconds": 7200,
    "params": {"namespace": "payments"},
}


def test_healthz_is_public(client: TestClient) -> None:
    r = client.get("/healthz", headers={"Authorization": ""})
    assert r.status_code == 200


def test_requires_token(client: TestClient) -> None:
    assert client.get("/v1/actors/me", headers={"Authorization": ""}).status_code == 401
    assert client.get("/v1/actors/me", headers=auth("wk_bogus")).status_code == 401


def test_only_admins_create_actors(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    r = client.post("/v1/actors", json={"kind": "human", "name": "x"}, headers=auth(dev["token"]))
    assert r.status_code == 403


def test_agent_requires_human_owner(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    r = client.post("/v1/actors", json={"kind": "agent", "name": "bot"})
    assert r.status_code == 422
    bot = make_actor("bot", kind="agent", owner_id=make_actor("dev")["id"])
    r = client.post("/v1/actors", json={"kind": "agent", "name": "bot2", "owner_id": bot["id"]})
    assert r.status_code == 422


def test_scoped_request_flows_to_approval(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev, lead = make_actor("dev"), make_actor("lead")
    r = client.post(
        "/v1/requests",
        json={
            "text": "Restart the payments pods in staging for 2 hours",
            "system_id": staging["id"],
            "scope": SCOPE,
        },
        headers=auth(dev["token"]),
    )
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["status"] == "pending_approval"
    assert req["decisions"][0]["outcome"] == "require_approval"

    r = client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve", "comment": "ok"},
        headers=auth(lead["token"]),
    )
    assert r.status_code == 200, r.text
    approved = r.json()
    assert approved["status"] == "approved"
    assert approved["expires_at"] is not None
    assert approved["approvals"][0]["approver_id"] == lead["id"]

    events = client.get("/v1/evidence", params={"request_id": req["id"]}).json()
    types = [e["event_type"] for e in events]
    assert types == [
        "request.submitted",
        "request.status_changed",
        "policy.decided",
        "request.status_changed",
        "approval.recorded",
        "request.status_changed",
    ]
    assert client.get("/v1/evidence/verify").json()["valid"] is True


def test_text_only_request_waits_for_scope(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    r = client.post(
        "/v1/requests", json={"text": "something is broken"}, headers=auth(dev["token"])
    )
    req = r.json()
    assert req["status"] == "submitted"

    other = make_actor("other")
    body = {"system_id": staging["id"], "scope": SCOPE}
    r = client.post(f"/v1/requests/{req['id']}/scope", json=body, headers=auth(other["token"]))
    assert r.status_code == 403
    r = client.post(f"/v1/requests/{req['id']}/scope", json=body, headers=auth(dev["token"]))
    assert r.json()["status"] == "pending_approval"


def test_segregation_of_duties(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    bot = make_actor("bot", kind="agent", owner_id=dev["id"])
    body = {"system_id": staging["id"], "scope": SCOPE}

    own = client.post("/v1/requests", json=body, headers=auth(dev["token"])).json()
    r = client.post(
        f"/v1/requests/{own['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(dev["token"]),
    )
    assert r.status_code == 403

    by_bot = client.post("/v1/requests", json=body, headers=auth(bot["token"])).json()
    assert by_bot["on_behalf_of_id"] == dev["id"]
    r = client.post(
        f"/v1/requests/{by_bot['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(dev["token"]),
    )
    assert r.status_code == 403, "agent owner must not approve the agent's request"


def test_agents_cannot_approve(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev, lead = make_actor("dev"), make_actor("lead")
    bot = make_actor("bot", kind="agent", owner_id=lead["id"])
    body = {"system_id": staging["id"], "scope": SCOPE}
    req = client.post("/v1/requests", json=body, headers=auth(dev["token"])).json()
    r = client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(bot["token"]),
    )
    assert r.status_code == 404  # agents cannot even see others' requests


def test_only_approvers_and_admins_approve(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev, peer, lead = make_actor("dev"), make_actor("peer", approver=False), make_actor("lead")
    body = {"system_id": staging["id"], "scope": SCOPE}

    def approve(req: dict, token: str | None = None) -> int:  # type: ignore[type-arg]
        headers = auth(token) if token else {}
        url = f"/v1/requests/{req['id']}/approvals"
        return client.post(url, json={"verdict": "approve"}, headers=headers).status_code

    first = client.post("/v1/requests", json=body, headers=auth(dev["token"])).json()
    assert approve(first, peer["token"]) == 403
    assert approve(first, lead["token"]) == 200
    second = client.post("/v1/requests", json=body, headers=auth(dev["token"])).json()
    assert approve(second) == 200, "admins can approve"
    assert peer["is_approver"] is False and lead["is_approver"] is True


def test_agents_cannot_be_approvers(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    owner = make_actor("dev")
    body = {"kind": "agent", "name": "bot", "owner_id": owner["id"], "is_approver": True}
    assert client.post("/v1/actors", json=body).status_code == 422


def test_agents_only_see_their_own_requests(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    bot = make_actor("bot", kind="agent", owner_id=dev["id"])
    client.post("/v1/requests", json={"text": "something"}, headers=auth(dev["token"]))
    mine = client.post("/v1/requests", json={"text": "mine"}, headers=auth(bot["token"])).json()
    listed = client.get("/v1/requests", headers=auth(bot["token"])).json()
    assert [r["id"] for r in listed] == [mine["id"]]


def test_deny_and_cancel(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev, lead = make_actor("dev"), make_actor("lead")
    body = {"system_id": staging["id"], "scope": SCOPE}
    req = client.post("/v1/requests", json=body, headers=auth(dev["token"])).json()
    r = client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "deny", "comment": "not during freeze"},
        headers=auth(lead["token"]),
    )
    assert r.json()["status"] == "denied"
    r = client.post(f"/v1/requests/{req['id']}/cancel", headers=auth(dev["token"]))
    assert r.status_code == 409

    req2 = client.post("/v1/requests", json=body, headers=auth(dev["token"])).json()
    r = client.post(f"/v1/requests/{req2['id']}/cancel", headers=auth(lead["token"]))
    assert r.status_code == 403
    r = client.post(f"/v1/requests/{req2['id']}/cancel", headers=auth(dev["token"]))
    assert r.json()["status"] == "cancelled"


def test_duration_is_capped(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    scope = {**SCOPE, "duration_seconds": 10 * 24 * 3600}
    r = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": scope},
        headers=auth(dev["token"]),
    )
    assert r.status_code == 422


def test_approval_expires(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev, lead = make_actor("dev"), make_actor("lead")
    scope = {**SCOPE, "duration_seconds": 1}
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": scope},
        headers=auth(dev["token"]),
    ).json()
    client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(lead["token"]),
    )
    import time

    time.sleep(1.1)
    assert client.get(f"/v1/requests/{req['id']}").json()["status"] == "expired"


def test_timestamps_are_utc_aware(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    req = client.post("/v1/requests", json={"text": "x"}, headers=auth(dev["token"])).json()
    assert req["created_at"].endswith(("Z", "+00:00"))


def test_duplicate_external_id_conflicts(client: TestClient) -> None:
    body = {"kind": "human", "name": "a", "external_id": "a@example.com"}
    assert client.post("/v1/actors", json=body).status_code == 201
    assert client.post("/v1/actors", json=body).status_code == 409


def test_cancel_after_expiry_records_expiry(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    import time

    dev, lead = make_actor("dev"), make_actor("lead")
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": {**SCOPE, "duration_seconds": 1}},
        headers=auth(dev["token"]),
    ).json()
    client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(lead["token"]),
    )
    time.sleep(1.1)
    r = client.post(f"/v1/requests/{req['id']}/cancel", headers=auth(dev["token"]))
    assert r.status_code == 409
    assert client.get(f"/v1/requests/{req['id']}").json()["status"] == "expired"
