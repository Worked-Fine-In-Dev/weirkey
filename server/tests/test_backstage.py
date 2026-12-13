import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from jwt.algorithms import ECAlgorithm
from sqlalchemy import update

from weirkey_server.api.app import create_app
from weirkey_server.backstage import BackstageAuth
from weirkey_server.config import Settings
from weirkey_server.db import Base
from weirkey_server.models import Actor

from .conftest import ADMIN_TOKEN, auth

ISSUER = "https://backstage.example.com/api/auth"
KEY = ec.generate_private_key(ec.SECP256R1())
OTHER_KEY = ec.generate_private_key(ec.SECP256R1())


class StaticJWKS(jwt.PyJWKClient):
    def __init__(self) -> None:
        super().__init__(f"{ISSUER}/.well-known/jwks.json")

    def fetch_data(self) -> Any:
        key = ECAlgorithm.to_jwk(KEY.public_key(), as_dict=True)
        return {"keys": [key | {"kid": "k1", "alg": "ES256", "use": "sig"}]}


def user_token(sub: str = "user:default/jane", key: Any = KEY, **overrides: Any) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": sub, "aud": "backstage", "iat": now, "exp": now + 3600}
    typ = overrides.pop("typ", "vnd.backstage.user")
    claims |= overrides
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": "k1", "typ": typ})


@pytest.fixture
def app(settings: Settings):  # type: ignore[no-untyped-def]
    app = create_app(settings, backstage=BackstageAuth(ISSUER, jwks=StaticJWKS()))
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    yield app
    Base.metadata.drop_all(app.state.engine)


def link(client: TestClient, actor: dict[str, Any], ref: str, by: str | None = None) -> None:
    body = {"external_id": f"backstage:{ref}"}
    r = client.patch(f"/v1/actors/{actor['id']}", json=body, headers=auth(by) if by else {})
    assert r.status_code == 200, r.text


def test_backstage_user_acts_as_the_linked_actor(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    jane = make_actor("jane")
    link(client, jane, "user:default/jane")
    r = client.get("/v1/actors/me", headers=auth(user_token()))
    assert r.status_code == 200, r.text
    assert r.json()["id"] == jane["id"]


def test_backstage_approvals_keep_separation_of_duties(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    dev, lee = make_actor("dev"), make_actor("lee")
    link(client, dev, "user:default/dev")
    other = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True})
    link(client, lee, "user:default/lee", by=other.json()["token"])
    bot = make_actor("bot", kind="agent", owner_id=dev["id"])
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    token = client.post(f"/v1/actors/{bot['id']}/tokens").json()["token"]
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
        headers=auth(token),
    ).json()
    assert req["status"] == "pending_approval"

    approve = f"/v1/requests/{req['id']}/approvals"
    yes = {"verdict": "approve"}
    r = client.post(approve, json=yes, headers=auth(user_token("user:default/dev")))
    assert r.status_code == 403, r.text
    r = client.post(approve, json=yes, headers=auth(user_token("user:default/lee")))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"


@pytest.mark.parametrize(
    "token",
    [
        user_token("user:default/nobody"),
        user_token(typ="vnd.backstage.limited-user"),
        user_token(typ="vnd.backstage.plugin"),
        user_token(iss="https://evil.example/api/auth"),
        user_token(aud="other"),
        user_token(exp=int(time.time()) - 60),
        user_token(key=OTHER_KEY),
        user_token("component:default/jane"),
        "not-a-jwt",
    ],
    ids=["unlinked", "limited", "plugin", "issuer", "audience", "expired", "key", "sub", "junk"],
)
def test_other_tokens_are_rejected(client: TestClient, make_actor, token: str) -> None:  # type: ignore[no-untyped-def]
    link(client, make_actor("jane"), "user:default/jane")
    link(client, make_actor("comp"), "component:default/jane")
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 401


def test_agents_and_disabled_actors_cannot_sign_in(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    owner = make_actor("owner")
    bot = make_actor("bot", kind="agent", owner_id=owner["id"])
    link(client, bot, "user:default/bot")
    r = client.get("/v1/actors/me", headers=auth(user_token("user:default/bot")))
    assert r.status_code == 401
    jane = make_actor("jane")
    link(client, jane, "user:default/jane")
    client.patch(f"/v1/actors/{jane['id']}", json={"disabled": True})
    assert client.get("/v1/actors/me", headers=auth(user_token())).status_code == 401


def test_rotating_a_token_needs_an_api_token(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    link(client, make_actor("jane"), "user:default/jane")
    assert client.post("/v1/actors/me/tokens", headers=auth(user_token())).status_code == 401


def test_backstage_tokens_are_ignored_when_not_configured(settings: Settings) -> None:
    app = create_app(settings)
    Base.metadata.create_all(app.state.engine)
    with TestClient(app) as c:
        jane = c.post(
            "/v1/actors",
            json={"kind": "human", "name": "jane", "external_id": "backstage:user:default/jane"},
            headers=auth(ADMIN_TOKEN),
        ).json()
        assert jane["external_id"] == "backstage:user:default/jane"
        assert c.get("/v1/actors/me", headers=auth(user_token())).status_code == 401
    Base.metadata.drop_all(app.state.engine)


def test_admin_cannot_approve_through_a_backstage_login_they_linked(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
    ).json()
    assert req["status"] == "pending_approval"
    link(client, make_actor("lee"), "user:default/admin")
    r = client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(user_token("user:default/admin")),
    )
    assert r.status_code == 403, r.text


def test_admin_cannot_approve_a_request_from_a_backstage_login_they_linked(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    link(client, make_actor("dev"), "user:default/dev")
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
        headers=auth(user_token("user:default/dev")),
    ).json()
    assert req["status"] == "pending_approval"
    approve = f"/v1/requests/{req['id']}/approvals"
    r = client.post(approve, json={"verdict": "approve"})
    assert r.status_code == 403, r.text
    assert "linked the sign-in" in r.json()["detail"]


def test_a_backstage_link_with_an_unknown_linker_fails_closed(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    ops = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True}).json()
    token = client.post(f"/v1/actors/{ops['id']}/tokens").json()["token"]
    lee = make_actor("lee")
    link(client, lee, "user:default/lee")
    with client.app.state.session_factory() as s:  # type: ignore[attr-defined]
        s.execute(update(Actor).where(Actor.id == lee["id"]).values(external_id_set_by_id=None))
        s.commit()
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
        headers=auth(token),
    ).json()
    approve = f"/v1/requests/{req['id']}/approvals"
    lee_login = auth(user_token("user:default/lee"))
    assert client.post(approve, json={"verdict": "approve"}, headers=lee_login).status_code == 403
    other = client.post("/v1/actors", json={"kind": "human", "name": "ops2", "is_admin": True})
    link(client, lee, "user:default/lee", by=other.json()["token"])
    r = client.post(approve, json={"verdict": "approve"}, headers=lee_login)
    assert r.status_code == 200, r.text


def _sign_in_admin(client: TestClient, ref: str) -> tuple[dict[str, Any], dict[str, str]]:
    ops = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True})
    assert ops.status_code == 201, ops.text
    link(client, ops.json(), ref)
    return ops.json(), auth(user_token(ref))


def test_relinking_revokes_tokens_minted_through_the_old_sign_in(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    ops, sso = _sign_in_admin(client, "user:default/ops")
    dev = make_actor("dev")
    own = client.post(f"/v1/actors/{ops['id']}/tokens", headers=sso).json()["token"]
    derived = client.post(f"/v1/actors/{dev['id']}/tokens", headers=auth(own)).json()["token"]
    unrelated = client.post(f"/v1/actors/{dev['id']}/tokens", headers=auth(ops["token"])).json()
    listed = client.get(f"/v1/actors/{dev['id']}/tokens").json()
    assert [t["issued_via_external_id"] for t in listed] == [
        None,
        "backstage:user:default/ops",
        None,
    ]

    link(client, ops, "user:default/ops2")
    for token in (own, derived):
        assert client.get("/v1/actors/me", headers=auth(token)).status_code == 401
    for token in (unrelated["token"], ops["token"], dev["token"]):
        assert client.get("/v1/actors/me", headers=auth(token)).status_code == 200
    events = [e for e in client.get("/v1/evidence").json() if e["event_type"] == "actor.updated"]
    assert events[-1]["payload"]["sign_in_tokens_revoked"] == 2


def test_unlinking_revokes_tokens_minted_through_the_sign_in(client: TestClient) -> None:
    ops, sso = _sign_in_admin(client, "user:default/ops")
    own = client.post(f"/v1/actors/{ops['id']}/tokens", headers=sso).json()["token"]
    rotated = client.post("/v1/actors/me/tokens", headers=auth(own)).json()["token"]
    r = client.patch(f"/v1/actors/{ops['id']}", json={"external_id": None})
    assert r.status_code == 200, r.text
    assert client.get("/v1/actors/me", headers=auth(rotated)).status_code == 401
