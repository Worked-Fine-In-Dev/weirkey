import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from sqlalchemy import update

from weirkey_server.api.app import create_app
from weirkey_server.backstage import AUDIENCE, ISSUER, TOKEN_TYPE, BackstageAuth
from weirkey_server.config import Settings
from weirkey_server.db import Base
from weirkey_server.models import Actor

from .conftest import ADMIN_TOKEN, auth, seed_root_admin

KEY = ed25519.Ed25519PrivateKey.generate()
OTHER_KEY = ed25519.Ed25519PrivateKey.generate()
PUBLIC_PEM = KEY.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
BACKSTAGE_KEY = ec.generate_private_key(ec.SECP256R1())


def assertion(
    sub: str = "user:default/jane",
    method: str = "GET",
    path: str = "/v1/actors/me",
    key: Any = KEY,
    **overrides: Any,
) -> str:
    """What the Backstage backend plugin signs for one call to Weirkey."""
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": sub,
        "htm": method,
        "htu": path,
        "iat": now,
        "exp": now + 60,
    }
    typ = overrides.pop("typ", TOKEN_TYPE)
    claims |= overrides
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="EdDSA", headers={"typ": typ})


def backstage_user_token(sub: str = "user:default/jane") -> str:
    """A user token as Backstage itself issues and forwards it to proxy targets and plugins."""
    now = int(time.time())
    claims = {"iss": "https://backstage.example.com/api/auth", "sub": sub, "aud": "backstage"}
    claims |= {"iat": now, "exp": now + 3600}
    headers = {"kid": "k1", "typ": "vnd.backstage.user"}
    return jwt.encode(claims, BACKSTAGE_KEY, algorithm="ES256", headers=headers)


def signed_in(
    sub: str = "user:default/jane", method: str = "GET", path: str = "/v1/actors/me"
) -> dict[str, str]:
    return auth(assertion(sub, method, path))


@pytest.fixture
def app(settings: Settings):  # type: ignore[no-untyped-def]
    app = create_app(settings, backstage=BackstageAuth(PUBLIC_PEM))
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    yield app
    Base.metadata.drop_all(app.state.engine)


def link(client: TestClient, actor: dict[str, Any], ref: str, by: str | None = None) -> None:
    body = {"external_id": f"backstage:{ref}"}
    r = client.patch(f"/v1/actors/{actor['id']}", json=body, headers=auth(by) if by else {})
    assert r.status_code == 200, r.text


def test_backstage_user_acts_as_the_linked_actor(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    jane = make_actor("jane")
    link(client, jane, "user:default/jane")
    r = client.get("/v1/actors/me", headers=signed_in())
    assert r.status_code == 200, r.text
    assert r.json()["id"] == jane["id"]


@pytest.mark.parametrize(
    "token",
    [
        assertion("user:default/nobody"),
        backstage_user_token(),
        assertion(typ="vnd.backstage.user"),
        assertion(iss="https://backstage.example.com/api/auth"),
        assertion(aud="backstage"),
        assertion(exp=int(time.time()) - 60),
        assertion(exp=int(time.time()) + 3600),
        assertion(iat=None),
        assertion(key=OTHER_KEY),
        assertion(method="POST"),
        assertion(path="/v1/actors/me/tokens"),
        assertion(htm=None),
        assertion(htu=None),
        assertion("component:default/jane"),
        jwt.encode({"sub": "user:default/jane"}, "k" * 32, algorithm="HS256"),
        "not-a-jwt",
    ],
    ids=[
        "unlinked",
        "backstage-token",
        "type",
        "issuer",
        "audience",
        "expired",
        "long-lived",
        "no-iat",
        "key",
        "method",
        "path",
        "no-method",
        "no-path",
        "sub",
        "hmac",
        "junk",
    ],
)
def test_other_tokens_are_rejected(client: TestClient, make_actor, token: str) -> None:  # type: ignore[no-untyped-def]
    link(client, make_actor("jane"), "user:default/jane")
    link(client, make_actor("comp"), "component:default/jane")
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 401


def test_agents_and_disabled_actors_cannot_sign_in(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    owner = make_actor("owner")
    bot = make_actor("bot", kind="agent", owner_id=owner["id"])
    link(client, bot, "user:default/bot")
    r = client.get("/v1/actors/me", headers=signed_in("user:default/bot"))
    assert r.status_code == 401
    jane = make_actor("jane")
    link(client, jane, "user:default/jane")
    client.patch(f"/v1/actors/{jane['id']}", json={"disabled": True})
    assert client.get("/v1/actors/me", headers=signed_in()).status_code == 401


def test_rotating_a_token_needs_an_api_token(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    link(client, make_actor("jane"), "user:default/jane")
    mint = signed_in(method="POST", path="/v1/actors/me/tokens")
    assert client.post("/v1/actors/me/tokens", headers=mint).status_code == 401


def test_backstage_tokens_are_ignored_when_not_configured(settings: Settings) -> None:
    app = create_app(settings)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    with TestClient(app) as c:
        jane = c.post(
            "/v1/actors",
            json={"kind": "human", "name": "jane", "external_id": "backstage:user:default/jane"},
            headers=auth(ADMIN_TOKEN),
        ).json()
        assert jane["external_id"] == "backstage:user:default/jane"
        assert c.get("/v1/actors/me", headers=signed_in()).status_code == 401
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
    approve = f"/v1/requests/{req['id']}/approvals"
    r = client.post(
        approve,
        json={"verdict": "approve"},
        headers=signed_in("user:default/admin", "POST", approve),
    )
    assert r.status_code == 403, r.text


def test_admin_cannot_approve_a_request_from_a_backstage_login_they_linked(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    ops = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True}).json()
    link(client, make_actor("dev"), "user:default/dev", by=ops["token"])
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
        headers=signed_in("user:default/dev", "POST", "/v1/requests"),
    ).json()
    assert req["status"] == "pending_approval"
    approve = f"/v1/requests/{req['id']}/approvals"
    r = client.post(approve, json={"verdict": "approve"}, headers=auth(ops["token"]))
    assert r.status_code == 403, r.text
    assert "linked the sign-in" in r.json()["detail"]


def test_a_backstage_link_with_an_unknown_linker_fails_closed(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    ops = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True}).json()
    lee = make_actor("lee")
    lee_token = client.post(f"/v1/actors/{lee['id']}/tokens", headers=auth(ops["token"]))
    lee_auth = auth(lee_token.json()["token"])
    dev = make_actor("dev")
    link(client, dev, "user:default/dev")
    with client.app.state.session_factory() as s:  # type: ignore[attr-defined]
        s.execute(update(Actor).where(Actor.id == dev["id"]).values(external_id_set_by_id=None))
        s.commit()
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()

    def ask() -> str:
        r = client.post(
            "/v1/requests",
            json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
            headers=signed_in("user:default/dev", "POST", "/v1/requests"),
        )
        assert r.status_code == 201, r.text
        return f"/v1/requests/{r.json()['id']}/approvals"

    approve = ask()
    assert client.post(approve, json={"verdict": "approve"}, headers=lee_auth).status_code == 403
    other = client.post("/v1/actors", json={"kind": "human", "name": "ops2", "is_admin": True})
    link(client, dev, "user:default/dev", by=other.json()["token"])
    r = client.post(ask(), json={"verdict": "approve"}, headers=lee_auth)
    assert r.status_code == 200, r.text


def _sign_in_admin(client: TestClient, ref: str) -> tuple[dict[str, Any], dict[str, str]]:
    """An admin linked to `ref`, and their sign-in for minting their own token."""
    ops = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True})
    assert ops.status_code == 201, ops.text
    link(client, ops.json(), ref)
    return ops.json(), signed_in(ref, "POST", f"/v1/actors/{ops.json()['id']}/tokens")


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


def test_a_forwarded_backstage_token_cannot_approve(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    # Backstage forwards the same user token to other proxy targets and backend plugins, so a
    # token replayed by one of them must not approve anything, nor may an assertion the plugin
    # signed, for this call or another.
    lee = make_actor("lee")
    other = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True})
    link(client, lee, "user:default/lee", by=other.json()["token"])
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    owner = make_actor("owner")
    bot = make_actor("bot", kind="agent", owner_id=owner["id"])
    token = client.post(f"/v1/actors/{bot['id']}/tokens").json()["token"]
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
        headers=auth(token),
    ).json()
    assert req["status"] == "pending_approval"

    approve = f"/v1/requests/{req['id']}/approvals"
    for replayed in (
        auth(backstage_user_token("user:default/lee")),
        signed_in("user:default/lee"),
        signed_in("user:default/lee", "POST", f"/v1/requests/{req['id']}/cancel"),
    ):
        r = client.post(approve, json={"verdict": "approve"}, headers=replayed)
        assert r.status_code == 401, r.text
    assert client.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"

    lee_login = signed_in("user:default/lee", "POST", approve)
    r = client.post(approve, json={"verdict": "approve"}, headers=lee_login)
    assert r.status_code == 403, r.text
    assert client.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"


def test_the_path_is_checked_below_the_root_path(settings: Settings) -> None:
    app = create_app(settings, backstage=BackstageAuth(PUBLIC_PEM))
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    with TestClient(app, root_path="/weirkey") as c:
        c.post(
            "/v1/actors",
            json={"kind": "human", "name": "jane", "external_id": "backstage:user:default/jane"},
            headers=auth(ADMIN_TOKEN),
        )
        assert c.get("/weirkey/v1/actors/me", headers=signed_in()).status_code == 200
        mounted = auth(assertion(path="/weirkey/v1/actors/me"))
        assert c.get("/weirkey/v1/actors/me", headers=mounted).status_code == 401
    Base.metadata.drop_all(app.state.engine)


def test_forwarded_backstage_tokens_are_no_longer_configurable() -> None:
    with pytest.raises(ValueError, match="WEIRKEY_BACKSTAGE_PUBLIC_KEY"):
        Settings(backstage_auth_url="https://backstage.example.com/api/auth")


@pytest.mark.parametrize(
    "pem",
    [
        "not a key",
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
        .decode(),
    ],
    ids=["junk", "ec"],
)
def test_the_public_key_must_be_ed25519(settings: Settings, pem: str) -> None:
    with pytest.raises(ValueError, match="WEIRKEY_BACKSTAGE_PUBLIC_KEY"):
        create_app(settings.model_copy(update={"backstage_public_key": pem}))


def test_configured_from_settings(settings: Settings) -> None:
    configured = settings.model_copy(update={"backstage_public_key": PUBLIC_PEM})
    backstage = create_app(configured).state.backstage
    assert backstage.user_ref(assertion(), "GET", "/v1/actors/me") == "user:default/jane"
    assert backstage.user_ref(assertion(key=OTHER_KEY), "GET", "/v1/actors/me") is None


def test_a_backstage_sign_in_cannot_decide_run_or_cancel(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    # The backend plugin signs an assertion for anyone holding the user's Backstage token, and
    # Backstage forwards that token to proxy targets and other backend plugins, so a Backstage
    # sign-in may view and ask but not approve, deny, run, cancel, re-scope or collect.
    ops = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True})
    ops_token = ops.json()["token"]
    dev, lee = make_actor("dev"), make_actor("lee")
    link(client, dev, "user:default/dev")
    link(client, lee, "user:default/lee", by=ops_token)
    lee_token = client.post(f"/v1/actors/{lee['id']}/tokens", headers=auth(ops_token))
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    ask = signed_in("user:default/dev", "POST", "/v1/requests")
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
        headers=ask,
    ).json()
    assert req["status"] == "pending_approval"

    for verdict in ("approve", "deny"):
        approve = f"/v1/requests/{req['id']}/approvals"
        lee_login = signed_in("user:default/lee", "POST", approve)
        r = client.post(approve, json={"verdict": verdict}, headers=lee_login)
        assert r.status_code == 403, r.text
        assert "web UI" in r.json()["detail"]
    assert client.get(f"/v1/requests/{req['id']}").json()["status"] == "pending_approval"

    r = client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(lee_token.json()["token"]),
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"

    for action, body in (
        ("execute", None),
        ("cancel", None),
        ("credentials", None),
        ("scope", {"system_id": prod["id"], "scope": req["scope"]}),
    ):
        path = f"/v1/requests/{req['id']}/{action}"
        r = client.post(path, json=body, headers=signed_in("user:default/dev", "POST", path))
        assert r.status_code == 403, f"{action}: {r.text}"
    assert client.get(f"/v1/requests/{req['id']}").json()["status"] == "approved"
