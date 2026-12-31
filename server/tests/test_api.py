import pytest
from fastapi.testclient import TestClient

from tests.conftest import auth
from weirkey_server.models import Actor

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


def test_agent_owner_optional_and_must_be_human(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    # Org-owned / vendor AI agent (e.g. Datadog Bits AI) needs no individual human owner.
    r = client.post("/v1/actors", json={"kind": "agent", "name": "datadog-bits-ai"})
    assert r.status_code == 201, r.text
    svc = r.json()
    assert svc["owner_id"] is None

    # Cannot spoof on_behalf_of_id when org-owned.
    dev = make_actor("dev")
    r = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE, "on_behalf_of_id": dev["id"]},
        headers=auth(svc["token"]),
    )
    assert r.status_code == 403

    # Can submit requests on its own (on_behalf_of_id stays null); cannot approve.
    r = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(svc["token"]),
    )
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["on_behalf_of_id"] is None
    assert (
        client.post(
            f"/v1/requests/{req['id']}/approvals",
            json={"verdict": "approve"},
            headers=auth(svc["token"]),
        ).status_code
        == 403
    )

    # Admin who minted the org-owned agent is still blocked by credential-controller SoD,
    # while an independent human approver can approve it.
    approver = make_actor("approver", approver=True)
    r = client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve"},
    )
    assert r.status_code == 403
    r = client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(approver["token"]),
    )
    assert r.status_code == 200, r.text

    # An explicit owner_id must still reference a human actor, never another agent.
    bot = make_actor("bot", kind="agent", owner_id=dev["id"])
    r = client.post("/v1/actors", json={"kind": "agent", "name": "bot2", "owner_id": bot["id"]})
    assert r.status_code == 422


def test_agent_owner_transfer_and_detach(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    alice, bob = make_actor("alice", approver=True), make_actor("bob", approver=True)
    bot = make_actor("bot", kind="agent", owner_id=alice["id"])

    # Submit a request while Alice owns bot, then transfer ownership to Bob.
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(bot["token"]),
    ).json()
    assert req["on_behalf_of_id"] == alice["id"]

    r = client.patch(f"/v1/actors/{bot['id']}", json={"owner_id": bob["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["owner_id"] == bob["id"]

    # SoD still blocks both the original owner (on_behalf_of_id) and the new owner.
    for person in (alice, bob):
        r = client.post(
            f"/v1/requests/{req['id']}/approvals",
            json={"verdict": "approve"},
            headers=auth(person["token"]),
        )
        assert r.status_code == 403

    # Transferring from a human owner revokes old static tokens so the former owner cannot keep
    # using a token they held. A freshly issued token works and survives disabling Alice.
    assert client.get("/v1/actors/me", headers=auth(bot["token"])).status_code == 401
    bob_bot_token = client.post(f"/v1/actors/{bot['id']}/tokens").json()["token"]
    assert client.patch(f"/v1/actors/{alice['id']}", json={"disabled": True}).status_code == 200
    assert client.get("/v1/actors/me", headers=auth(bob_bot_token)).status_code == 200

    # Transferring to a disabled human, another agent, or updating a human's owner is refused.
    r = client.patch(f"/v1/actors/{bot['id']}", json={"owner_id": alice["id"]})
    assert r.status_code == 422
    assert client.patch(f"/v1/actors/{bot['id']}", json={"owner_id": bot["id"]}).status_code == 422
    assert client.patch(f"/v1/actors/{bob['id']}", json={"owner_id": bob["id"]}).status_code == 422

    # Detaching to org-owned (owner_id: null) revokes Bob's token; a new one survives disabling Bob.
    r = client.patch(f"/v1/actors/{bot['id']}", json={"owner_id": None})
    assert r.status_code == 200, r.text
    assert r.json()["owner_id"] is None
    assert client.get("/v1/actors/me", headers=auth(bob_bot_token)).status_code == 401
    org_bot_token = client.post(f"/v1/actors/{bot['id']}/tokens").json()["token"]
    assert client.patch(f"/v1/actors/{bob['id']}", json={"disabled": True}).status_code == 200
    assert client.get("/v1/actors/me", headers=auth(org_bot_token)).status_code == 200
    r = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(org_bot_token),
    )
    assert r.status_code == 201 and r.json()["on_behalf_of_id"] is None


def test_rotate_my_token_rejects_concurrently_revoked_token(
    client: TestClient, make_actor, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    from weirkey_server.api.routes import actors as actors_route
    from weirkey_server.auth import revoke_tokens

    alice = make_actor("alice")
    bot = client.post(
        "/v1/actors",
        json={"kind": "agent", "name": "race-bot", "owner_id": alice["id"]},
    ).json()

    real_get = actors_route._get

    def revoke_just_before_lock(session, actor_id, *, for_update=False):  # type: ignore[no-untyped-def]
        actor = real_get(session, actor_id, for_update=for_update)
        if for_update and actor_id == bot["id"]:
            revoke_tokens(session, actor)
        return actor

    before_ids = [t["id"] for t in client.get(f"/v1/actors/{bot['id']}/tokens").json()]
    monkeypatch.setattr(actors_route, "_get", revoke_just_before_lock)
    r = client.post("/v1/actors/me/tokens", headers=auth(bot["token"]))
    assert r.status_code == 401
    assert [t["id"] for t in client.get(f"/v1/actors/{bot['id']}/tokens").json()] == before_ids


def test_create_token_rejects_concurrently_changed_owner(
    client: TestClient, make_actor, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    from weirkey_server.api.routes import actors as actors_route

    alice = make_actor("alice")
    bot = client.post("/v1/actors", json={"kind": "agent", "name": "issue-race-bot"}).json()
    real_lock = actors_route._lock_actors

    def assign_owner_at_lock(session, *actor_ids, sign_in=None):  # type: ignore[no-untyped-def]
        real_lock(session, *actor_ids, sign_in=sign_in)
        row = actors_route._get(session, bot["id"], for_update=True)
        row.owner_id = alice["id"]

    before_ids = [t["id"] for t in client.get(f"/v1/actors/{bot['id']}/tokens").json()]
    monkeypatch.setattr(actors_route, "_lock_actors", assign_owner_at_lock)
    r = client.post(f"/v1/actors/{bot['id']}/tokens")
    assert r.status_code == 409
    assert [t["id"] for t in client.get(f"/v1/actors/{bot['id']}/tokens").json()] == before_ids


def test_revoke_actor_tokens_locks_actor_row(
    client: TestClient, make_actor, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    from weirkey_server.api.routes import actors as actors_route

    alice = make_actor("alice")
    seen: list[tuple[str, bool]] = []
    real_get = actors_route._get

    def spy_get(session, actor_id, *, for_update=False):  # type: ignore[no-untyped-def]
        seen.append((actor_id, for_update))
        return real_get(session, actor_id, for_update=for_update)

    monkeypatch.setattr(actors_route, "_get", spy_get)
    r = client.delete(f"/v1/actors/{alice['id']}/tokens")
    assert r.status_code == 200 and r.json()["revoked"] == 1
    assert (alice["id"], True) in seen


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


def _second_admin(client: TestClient) -> dict:  # type: ignore[type-arg]
    r = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True})
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def test_admin_cannot_approve_a_request_made_with_a_token_they_minted(  # type: ignore[no-untyped-def]
    client: TestClient, make_actor, staging
) -> None:
    dev, ops = make_actor("dev"), _second_admin(client)
    minted = client.post(f"/v1/actors/{dev['id']}/tokens", headers=auth(ops["token"])).json()
    body = {"system_id": staging["id"], "scope": SCOPE}
    req = client.post("/v1/requests", json=body, headers=auth(minted["token"])).json()
    assert req["status"] == "pending_approval"
    url = f"/v1/requests/{req['id']}/approvals"
    r = client.post(url, json={"verdict": "approve"}, headers=auth(ops["token"]))
    assert r.status_code == 403 and "segregation of duties" in r.json()["detail"]
    # Another admin, who issued neither token, still can.
    other = client.post(url, json={"verdict": "approve"}, headers=auth(make_actor("lead")["token"]))
    assert other.status_code == 200, other.text


def test_admin_cannot_approve_for_an_agent_they_created(  # type: ignore[no-untyped-def]
    client: TestClient, make_actor, staging
) -> None:
    dev, ops = make_actor("dev"), _second_admin(client)
    agent = {"kind": "agent", "name": "deploy-bot", "owner_id": dev["id"]}
    bot = client.post("/v1/actors", json=agent, headers=auth(ops["token"])).json()
    body = {"system_id": staging["id"], "scope": SCOPE}
    req = client.post("/v1/requests", json=body, headers=auth(bot["token"])).json()
    url = f"/v1/requests/{req['id']}/approvals"
    r = client.post(url, json={"verdict": "approve"}, headers=auth(ops["token"]))
    assert r.status_code == 403


def test_admin_cannot_approve_a_request_scoped_with_a_token_they_minted(  # type: ignore[no-untyped-def]
    client: TestClient, make_actor, staging
) -> None:
    dev, ops = make_actor("dev"), _second_admin(client)
    req = client.post("/v1/requests", json={"text": "fix it"}, headers=auth(dev["token"])).json()
    minted = client.post(f"/v1/actors/{dev['id']}/tokens", headers=auth(ops["token"])).json()
    body = {"system_id": staging["id"], "scope": SCOPE}
    r = client.post(f"/v1/requests/{req['id']}/scope", json=body, headers=auth(minted["token"]))
    assert r.json()["status"] == "pending_approval"
    url = f"/v1/requests/{req['id']}/approvals"
    r = client.post(url, json={"verdict": "approve"}, headers=auth(ops["token"]))
    assert r.status_code == 403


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
    admin = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True})
    assert approve(second, admin.json()["token"]) == 200, "admins can approve"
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


def test_oversized_scope_is_rejected(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    base = {"action": "kubernetes.rollout_restart", "duration_seconds": 60}
    for scope in (
        {**base, "resources": [f"deployment/d{i}" for i in range(51)]},
        {**base, "resources": ["deployment/" + "x" * 300]},
        {**base, "resources": ["deployment/a"], "params": {"blob": "x" * 5000}},
    ):
        r = client.post(
            "/v1/requests",
            json={"system_id": staging["id"], "scope": scope},
            headers=auth(dev["token"]),
        )
        assert r.status_code == 422, r.text
    assert client.get("/v1/requests").json() == []


def test_scope_resource_with_control_characters_is_rejected(  # type: ignore[no-untyped-def]
    client: TestClient, make_actor, staging
) -> None:
    dev = make_actor("dev")
    base = {"action": "kubernetes.rollout_restart", "duration_seconds": 60}
    for bad in ("\n", "\r", "\t", "\x00", "\x1b", "\x85", "\u2028", "\u2029", "\u202e"):
        scope = {**base, "resources": [f"deployment/a{bad}Duration: 5 min", "deployment/b"]}
        r = client.post(
            "/v1/requests",
            json={"system_id": staging["id"], "scope": scope},
            headers=auth(dev["token"]),
        )
        assert r.status_code == 422, (repr(bad), r.text)
    assert client.get("/v1/requests").json() == []


def test_scope_param_names_must_be_identifiers(  # type: ignore[no-untyped-def]
    client: TestClient, make_actor, staging
) -> None:
    dev = make_actor("dev")
    base = {"action": "kubernetes.scale", "resources": ["deployment/a"], "duration_seconds": 60}
    # Names that could make one parameter look like part of another's value to an approver.
    crafted = ('reason="was', 'before" , replicas', "a,b", "a=b", "a b", "", "1x", "/x", "k\u2028")
    for bad in (*crafted, "x" * 65):
        scope = {**base, "params": {bad: 1, "replicas": 500}}
        r = client.post(
            "/v1/requests",
            json={"system_id": staging["id"], "scope": scope},
            headers=auth(dev["token"]),
        )
        assert r.status_code == 422, (repr(bad), r.text)
    assert client.get("/v1/requests").json() == []
    names = ("replicas", "appNamespace", "history_id", "app/tier", "app.kubernetes.io/name")
    names = (*names, "x" * 64)
    scope = {**base, "params": dict.fromkeys(names, 1)}
    r = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": scope},
        headers=auth(dev["token"]),
    )
    assert r.status_code == 201, r.text


def test_admin_minted_token_cannot_approve_admins_request(
    client: TestClient,
    make_actor,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    lead = make_actor("lead")
    boss = _admin(client, "boss")
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(boss["token"]),
    ).json()
    url = f"/v1/requests/{req['id']}/approvals"
    minted = client.post(f"/v1/actors/{lead['id']}/tokens", headers=auth(boss["token"])).json()[
        "token"
    ]
    # Rotating keeps the issuer: the admin holding the minted token could rotate it too.
    rotated = client.post("/v1/actors/me/tokens", headers=auth(minted)).json()["token"]
    assert client.get("/v1/actors/me", headers=auth(lead["token"])).status_code == 401
    assert client.get("/v1/actors/me", headers=auth(minted)).status_code == 401
    r = client.post(url, json={"verdict": "approve"}, headers=auth(rotated))
    assert r.status_code == 403 and "another admin" in r.json()["detail"]

    other_admin = client.post("/v1/actors", json={"name": "ops", "kind": "human", "is_admin": True})
    from_other = client.post(
        f"/v1/actors/{lead['id']}/tokens", headers=auth(other_admin.json()["token"])
    ).json()["token"]
    r = client.post(url, json={"verdict": "approve"}, headers=auth(from_other))
    assert r.status_code == 200, r.text


def _admin(client: TestClient, name: str, by: str | None = None) -> dict:  # type: ignore[type-arg]
    body = {"name": name, "kind": "human", "is_admin": True}
    r = client.post("/v1/actors", json=body, headers=auth(by) if by else {})
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def test_admin_who_minted_requester_and_approver_tokens_cannot_pass_approval(
    client: TestClient,
    make_actor,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    dev, lead, ops = make_actor("dev"), make_actor("lead"), _admin(client, "ops")
    bot = client.post(
        "/v1/actors",
        json={"kind": "agent", "name": "bot", "owner_id": dev["id"]},
        headers=auth(ops["token"]),
    ).json()
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(bot["token"]),
    ).json()
    url = f"/v1/requests/{req['id']}/approvals"
    minted = client.post(f"/v1/actors/{lead['id']}/tokens", headers=auth(ops["token"])).json()
    r = client.post(url, json={"verdict": "approve"}, headers=auth(minted["token"]))
    assert r.status_code == 403 and "segregation of duties" in r.json()["detail"]
    r = client.post(url, json={"verdict": "approve"}, headers=auth(lead["token"]))
    assert r.status_code == 200, r.text


def test_admin_cannot_approve_through_admins_they_set_up(
    client: TestClient,
    make_actor,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    a = _admin(client, "a")
    a2 = _admin(client, "a2", by=a["token"])
    body = {"kind": "human", "name": "s", "is_approver": True}
    s = client.post("/v1/actors", json=body, headers=auth(a2["token"])).json()
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(s["token"]),
    ).json()
    url = f"/v1/requests/{req['id']}/approvals"

    r = client.post(url, json={"verdict": "approve"}, headers=auth(a["token"]))
    assert r.status_code == 403 and "set up an admin who did" in r.json()["detail"]

    a3 = _admin(client, "a3", by=a2["token"])
    r = client.post(url, json={"verdict": "approve"}, headers=auth(a3["token"]))
    assert r.status_code == 403, r.text
    via_a3 = client.post(f"/v1/actors/{a['id']}/tokens", headers=auth(a3["token"])).json()
    r = client.post(url, json={"verdict": "approve"}, headers=auth(via_a3["token"]))
    assert r.status_code == 403, r.text
    lead = make_actor("lead")
    via_a2 = client.post(f"/v1/actors/{lead['id']}/tokens", headers=auth(a2["token"])).json()
    r = client.post(url, json={"verdict": "approve"}, headers=auth(via_a2["token"]))
    assert r.status_code == 403, r.text

    r = client.post(url, json={"verdict": "approve"}, headers=auth(lead["token"]))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("relink", ["slack:UX", None])
def test_relinking_keeps_earlier_linkers_in_the_approval_check(
    client: TestClient,
    make_actor,
    staging,  # type: ignore[no-untyped-def]
    relink: str | None,
) -> None:
    a, x, y = _admin(client, "a"), _admin(client, "x"), _admin(client, "y")
    # A points X's sign-in at their own Slack, so A can act as X until it is relinked.
    r = client.patch(
        f"/v1/actors/{x['id']}", json={"external_id": "slack:UA"}, headers=auth(a["token"])
    )
    assert r.status_code == 200, r.text
    body = {"kind": "human", "name": "s"}
    s = client.post("/v1/actors", json=body, headers=auth(x["token"])).json()
    r = client.patch(
        f"/v1/actors/{x['id']}", json={"external_id": relink}, headers=auth(y["token"])
    )
    assert r.status_code == 200, r.text
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(s["token"]),
    ).json()
    url = f"/v1/requests/{req['id']}/approvals"

    r = client.post(url, json={"verdict": "approve"}, headers=auth(a["token"]))
    assert r.status_code == 403 and "segregation of duties" in r.json()["detail"]
    r = client.post(url, json={"verdict": "approve"}, headers=auth(make_actor("lead")["token"]))
    assert r.status_code == 200, r.text


def test_actor_creator_is_recorded(client: TestClient, session) -> None:  # type: ignore[no-untyped-def]
    ops = _admin(client, "ops")
    dev = client.post(
        "/v1/actors", json={"kind": "human", "name": "dev"}, headers=auth(ops["token"])
    ).json()
    assert session.get(Actor, dev["id"]).created_by_id == ops["id"]
    assert session.get(Actor, ops["id"]).created_by_id is not None


def test_actor_flags_cannot_be_null(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    for field in ("is_approver", "disabled"):
        r = client.patch(f"/v1/actors/{dev['id']}", json={field: None})
        assert r.status_code == 422, r.text


def test_disable_and_revoke(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    dev, ops = make_actor("dev"), make_actor("ops")
    assert client.delete(f"/v1/actors/{dev['id']}/tokens").json() == {"revoked": 1}
    assert client.get("/v1/actors/me", headers=auth(dev["token"])).status_code == 401

    r = client.patch(f"/v1/actors/{ops['id']}", json={"disabled": True})
    assert r.status_code == 200 and r.json()["disabled"] is True
    assert client.get("/v1/actors/me", headers=auth(ops["token"])).status_code == 401
    assert client.post(f"/v1/actors/{ops['id']}/tokens").status_code == 422
    me = client.get("/v1/actors/me").json()
    assert client.patch(f"/v1/actors/{me['id']}", json={"disabled": True}).status_code == 422


def test_disabling_an_owner_cuts_off_its_agents(client: TestClient, make_actor, staging) -> None:  # type: ignore[no-untyped-def]
    owner, other = make_actor("owner"), make_actor("other")
    bot = make_actor("bot", kind="agent", owner_id=owner["id"])
    other_bot = make_actor("other-bot", kind="agent", owner_id=other["id"])
    report = make_actor("report", owner_id=owner["id"])  # owner_id on a human means nothing
    scope = {"action": "kubernetes.rollout_restart", "resources": ["d/x"], "duration_seconds": 60}
    body = {"system_id": staging["id"], "scope": scope}

    assert client.patch(f"/v1/actors/{owner['id']}", json={"disabled": True}).status_code == 200
    assert client.post("/v1/requests", json=body, headers=auth(bot["token"])).status_code == 401
    r = client.post("/v1/requests", json=body, headers=auth(other_bot["token"]))
    assert r.status_code == 201, r.text
    event = [e for e in client.get("/v1/evidence").json() if e["event_type"] == "actor.updated"][-1]
    assert event["payload"]["agent_tokens_revoked"] == {bot["id"]: 1}
    assert client.get("/v1/actors/me", headers=auth(report["token"])).status_code == 200

    assert client.post(f"/v1/actors/{bot['id']}/tokens").status_code == 422
    r = client.post("/v1/actors", json={"kind": "agent", "name": "b2", "owner_id": owner["id"]})
    assert r.status_code == 422


def test_agent_token_is_refused_while_its_owner_is_disabled(
    client: TestClient, make_actor, session
) -> None:  # type: ignore[no-untyped-def]
    owner = make_actor("owner")
    bot = make_actor("bot", kind="agent", owner_id=owner["id"])
    session.get(Actor, owner["id"]).disabled = True  # e.g. disabled before tokens were cascaded
    session.commit()
    assert client.get("/v1/actors/me", headers=auth(bot["token"])).status_code == 401
    session.get(Actor, owner["id"]).disabled = False
    session.commit()
    assert client.get("/v1/actors/me", headers=auth(bot["token"])).status_code == 200


def test_link_external_id_on_existing_actor(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    lead, other = make_actor("lead"), make_actor("other")
    r = client.patch(f"/v1/actors/{lead['id']}", json={"external_id": "slack:U1"})
    assert r.status_code == 200 and r.json()["external_id"] == "slack:U1"
    r = client.patch(f"/v1/actors/{other['id']}", json={"external_id": "slack:U1"})
    assert r.status_code == 409
    bot = make_actor("bot", kind="agent", owner_id=lead["id"])
    assert client.patch(f"/v1/actors/{bot['id']}", json={"is_approver": True}).status_code == 422


def test_create_system_validates_managed_labels(client: TestClient) -> None:
    for kind in ("ack", "aso", "kcc", "crossplane"):
        for bad in ({}, {"bad key!": "payments"}, {"team": ""}):
            r = client.post(
                "/v1/systems",
                json={
                    "name": f"{kind}-bad-{len(bad)}",
                    "kind": kind,
                    "environment": "staging",
                    "config": {"namespace": "cloud", "managed_labels": bad},
                },
            )
            assert r.status_code == 422, f"{kind} accepted {bad!r}: {r.text}"
        r = client.post(
            "/v1/systems",
            json={
                "name": f"{kind}-ok",
                "kind": kind,
                "environment": "staging",
                "config": {"namespace": "cloud", "managed_labels": {"team": "payments"}},
            },
        )
        assert r.status_code == 201, r.text
