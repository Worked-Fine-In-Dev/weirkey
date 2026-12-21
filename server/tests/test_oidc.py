import json
import threading
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from sqlalchemy.orm import Session

from weirkey_server.api.app import create_app
from weirkey_server.bootstrap import ensure_bootstrap_admin
from weirkey_server.config import Settings
from weirkey_server.db import Base
from weirkey_server.oidc import DiscoveryUnavailable, OidcAuth

from .conftest import ADMIN_TOKEN, BOOTSTRAP_TOKEN, auth, seed_root_admin
from .test_api import SCOPE

ISSUER = "https://acme.okta.com/oauth2/default"
CLIENT_ID = "0oa-weirkey"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwks_data() -> dict[str, Any]:
    key = json.loads(RSAAlgorithm.to_jwk(KEY.public_key()))
    return {"keys": [key | {"kid": "k1", "alg": "RS256", "use": "sig"}]}


class StaticJWKS(jwt.PyJWKClient):
    def __init__(self) -> None:
        super().__init__(f"{ISSUER}/v1/keys")

    def fetch_data(self) -> Any:
        return jwks_data()


def id_token(sub: str = "00u-jane", key: Any = KEY, alg: str = "RS256", **overrides: Any) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": sub, "aud": CLIENT_ID, "iat": now, "exp": now + 3600}
    claims |= overrides
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": "k1"})


def make_app(settings: Settings, oidc: OidcAuth | None):  # type: ignore[no-untyped-def]
    app = create_app(settings, oidc=oidc)
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    return app


@pytest.fixture
def app(settings: Settings):  # type: ignore[no-untyped-def]
    app = make_app(
        settings, OidcAuth(ISSUER, CLIENT_ID, jwks=StaticJWKS(), http=discovery(ISSUER, []))
    )
    yield app
    Base.metadata.drop_all(app.state.engine)


def link(client: TestClient, actor: dict[str, Any], value: str, by: str | None = None) -> None:
    body = {"external_id": f"oidc:{value}"}
    r = client.patch(f"/v1/actors/{actor['id']}", json=body, headers=auth(by) if by else {})
    assert r.status_code == 200, r.text


def test_signed_in_user_acts_as_the_linked_actor(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    jane = make_actor("jane")
    link(client, jane, "00u-jane")
    r = client.get("/v1/actors/me", headers=auth(id_token()))
    assert r.status_code == 200, r.text
    assert r.json()["id"] == jane["id"]


def test_admin_api_token_still_works(client: TestClient) -> None:
    assert client.get("/v1/actors/me", headers=auth(ADMIN_TOKEN)).status_code == 200


def test_approvals_keep_separation_of_duties(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    dev, lee = make_actor("dev"), make_actor("lee")
    link(client, dev, "00u-dev")
    ops = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True})
    link(client, lee, "00u-lee", by=ops.json()["token"])
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
        headers=auth(id_token("00u-dev")),
    ).json()
    assert req["status"] == "pending_approval"
    approve = f"/v1/requests/{req['id']}/approvals"
    yes = {"verdict": "approve"}
    assert client.post(approve, json=yes, headers=auth(id_token("00u-dev"))).status_code == 403
    r = client.post(approve, json=yes, headers=auth(id_token("00u-lee")))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"


def test_admin_cannot_approve_through_a_login_they_linked(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
    ).json()
    assert req["status"] == "pending_approval"
    link(client, make_actor("lee"), "00u-admin")
    r = client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(id_token("00u-admin")),
    )
    assert r.status_code == 403, r.text


def test_admin_cannot_approve_a_request_from_a_login_they_linked(
    client: TestClient,
    make_actor,  # type: ignore[no-untyped-def]
) -> None:
    ops = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True}).json()
    link(client, make_actor("dev"), "00u-dev", by=ops["token"])
    prod = client.post(
        "/v1/systems", json={"name": "prod", "kind": "kubernetes", "environment": "production"}
    ).json()
    req = client.post(
        "/v1/requests",
        json={"text": "restart the payments pods for 30 minutes", "system_id": prod["id"]},
        headers=auth(id_token("00u-dev")),
    ).json()
    assert req["status"] == "pending_approval"
    r = client.post(
        f"/v1/requests/{req['id']}/approvals",
        json={"verdict": "approve"},
        headers=auth(ops["token"]),
    )
    assert r.status_code == 403, r.text
    assert "linked the sign-in" in r.json()["detail"]


@pytest.mark.parametrize(
    "token",
    [
        id_token("00u-nobody"),
        id_token(iss="https://evil.example/oauth2/default"),
        id_token(aud="another-app"),
        id_token(aud=[CLIENT_ID, "another-app"]),
        id_token(aud=[CLIENT_ID, "another-app"], azp="another-app"),
        id_token(exp=int(time.time()) - 60),
        id_token(iat=None),
        id_token(key=OTHER_KEY),
        id_token(key="a-shared-secret-at-least-32-bytes-long", alg="HS256"),
        jwt.encode({"iss": ISSUER, "sub": "00u-jane", "aud": CLIENT_ID}, None, algorithm="none"),
        "not-a-jwt",
    ],
    ids=[
        "unlinked",
        "issuer",
        "audience",
        "several-audiences-no-azp",
        "several-audiences-other-azp",
        "expired",
        "no-iat",
        "key",
        "hs256",
        "alg-none",
        "junk",
    ],
)
def test_other_tokens_are_rejected(client: TestClient, make_actor, token: str) -> None:  # type: ignore[no-untyped-def]
    link(client, make_actor("jane"), "00u-jane")
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 401


def test_several_audiences_with_our_azp_are_accepted(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    link(client, make_actor("jane"), "00u-jane")
    token = id_token(aud=[CLIENT_ID, "another-app"], azp=CLIENT_ID)
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 200


def test_agents_and_disabled_actors_cannot_sign_in(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    owner = make_actor("owner")
    bot = make_actor("bot", kind="agent", owner_id=owner["id"])
    link(client, bot, "00u-bot")
    assert client.get("/v1/actors/me", headers=auth(id_token("00u-bot"))).status_code == 401
    jane = make_actor("jane")
    link(client, jane, "00u-jane")
    client.patch(f"/v1/actors/{jane['id']}", json={"disabled": True})
    assert client.get("/v1/actors/me", headers=auth(id_token())).status_code == 401


def test_rotating_a_token_needs_an_api_token(client: TestClient, make_actor) -> None:  # type: ignore[no-untyped-def]
    link(client, make_actor("jane"), "00u-jane")
    assert client.post("/v1/actors/me/tokens", headers=auth(id_token())).status_code == 401


def test_email_claim_must_not_be_unverified(settings: Settings) -> None:
    app = make_app(
        settings,
        OidcAuth(ISSUER, CLIENT_ID, "email", jwks=StaticJWKS(), http=discovery(ISSUER, [])),
    )
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {ADMIN_TOKEN}"
        jane = c.post("/v1/actors", json={"kind": "human", "name": "jane"}).json()
        link(c, jane, "jane@acme.com")
        ok = id_token(email="jane@acme.com", email_verified=True)
        assert c.get("/v1/actors/me", headers=auth(ok)).status_code == 200
        for verified in (False, "true", None):
            bad = id_token(email="jane@acme.com", email_verified=verified)
            assert c.get("/v1/actors/me", headers=auth(bad)).status_code == 401
    Base.metadata.drop_all(app.state.engine)


def test_entra_object_id_claim(settings: Settings) -> None:
    app = make_app(
        settings, OidcAuth(ISSUER, CLIENT_ID, "oid", jwks=StaticJWKS(), http=discovery(ISSUER, []))
    )
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {ADMIN_TOKEN}"
        jane = c.post("/v1/actors", json={"kind": "human", "name": "jane"}).json()
        link(c, jane, "6f1c-jane")
        r = c.get("/v1/actors/me", headers=auth(id_token(oid="6f1c-jane")))
        assert r.status_code == 200
        assert r.json()["id"] == jane["id"]
        assert c.get("/v1/actors/me", headers=auth(id_token())).status_code == 401
    Base.metadata.drop_all(app.state.engine)


@pytest.mark.parametrize("claim", ["preferred_username", "name", "upn", "EMAIL", ""])
def test_user_editable_claims_are_refused(settings: Settings, claim: str) -> None:
    with pytest.raises(ValueError, match="WEIRKEY_OIDC_USER_CLAIM"):
        OidcAuth(ISSUER, CLIENT_ID, claim)
    update = {"oidc_issuer": ISSUER, "oidc_client_id": CLIENT_ID, "oidc_user_claim": claim}
    with pytest.raises(ValueError, match="WEIRKEY_OIDC_USER_CLAIM"):
        create_app(settings.model_copy(update=update))


def test_auth_config_is_public(client: TestClient) -> None:
    r = client.get("/v1/auth/config", headers={"Authorization": ""})
    assert r.status_code == 200
    assert r.json() == {"oidc": {"issuer": ISSUER, "client_id": CLIENT_ID, "user_claim": "sub"}}


def test_auth_config_without_oidc(settings: Settings) -> None:
    app = make_app(settings, None)
    with TestClient(app) as c:
        assert c.get("/v1/auth/config").json() == {"oidc": None}
        assert c.get("/v1/actors/me", headers=auth(id_token())).status_code == 401
    Base.metadata.drop_all(app.state.engine)


def test_both_settings_are_needed(settings: Settings) -> None:
    with pytest.raises(ValueError, match="WEIRKEY_OIDC_CLIENT_ID"):
        create_app(settings.model_copy(update={"oidc_issuer": ISSUER}))


def discovery(issuer: str, calls: list[str], jwks_uri: str = f"{ISSUER}/v1/keys") -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"issuer": issuer, "jwks_uri": jwks_uri})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_keys_come_from_the_discovery_document(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: jwks_data())
    oidc = OidcAuth(ISSUER, CLIENT_ID, http=discovery(ISSUER, calls))
    assert oidc.subject("not-a-jwt") is None
    assert calls == []  # junk is refused before anything is fetched
    assert oidc.subject(id_token()) == "00u-jane"
    assert oidc.subject(id_token()) == "00u-jane"
    assert calls == [f"{ISSUER}/.well-known/openid-configuration"]


def test_discovery_must_name_the_configured_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: jwks_data())
    oidc = OidcAuth(ISSUER, CLIENT_ID, http=discovery("https://evil.example", []))
    with pytest.raises(DiscoveryUnavailable):
        oidc.subject(id_token())


def test_keys_must_come_over_https(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: jwks_data())
    http = discovery(ISSUER, [], jwks_uri="http://acme.okta.com/keys")
    with pytest.raises(DiscoveryUnavailable):
        OidcAuth(ISSUER, CLIENT_ID, http=http).subject(id_token())
    with pytest.raises(ValueError, match="https"):
        OidcAuth("http://acme.okta.com", CLIENT_ID)


def test_a_fixed_jwks_uri_is_picked_up_without_a_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: jwks_data())
    uris = iter(["http://acme.okta.com/keys", f"{ISSUER}/v1/keys"])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"issuer": ISSUER, "jwks_uri": next(uris)})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    oidc = OidcAuth(ISSUER, CLIENT_ID, http=http, retry_after=0)
    with pytest.raises(DiscoveryUnavailable):
        oidc.subject(id_token())
    assert oidc.subject(id_token()) == "00u-jane"


def test_a_failed_fetch_is_not_retried_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: jwks_data())
    calls: list[str] = []
    oidc = OidcAuth(ISSUER, CLIENT_ID, http=discovery("https://evil.example", calls))
    for _ in range(5):
        with pytest.raises(DiscoveryUnavailable):
            oidc.subject(id_token())
    assert len(calls) == 1


def test_tokens_do_not_wait_for_a_fetch_in_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: jwks_data())
    fetching, release = threading.Event(), threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        fetching.set()
        release.wait(5)
        return httpx.Response(200, json={"issuer": ISSUER, "jwks_uri": f"{ISSUER}/v1/keys"})

    oidc = OidcAuth(ISSUER, CLIENT_ID, http=httpx.Client(transport=httpx.MockTransport(handler)))
    stop = oidc.start()
    try:
        assert fetching.wait(5)
        start = time.monotonic()
        with pytest.raises(DiscoveryUnavailable):
            oidc.subject(id_token())
        assert oidc.browser_origins() == ["https://acme.okta.com"]
        assert time.monotonic() - start < 0.5
        release.set()
        assert oidc.loaded.wait(5)
        assert oidc.subject(id_token()) == "00u-jane"
    finally:
        release.set()
        stop.set()


def test_tokens_get_a_retry_while_the_provider_is_unavailable(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: jwks_data())
    calls: list[str] = []
    oidc = OidcAuth(ISSUER, CLIENT_ID, http=discovery("https://evil.example", calls))
    app = make_app(settings, oidc)
    with TestClient(app) as c:
        r = c.get("/v1/actors/me", headers=auth(id_token()))
        assert r.status_code == 503, r.text
        assert r.headers["retry-after"] == "30"
        assert c.get("/v1/actors/me", headers=auth("not-a-jwt")).status_code == 401
        assert c.get("/v1/actors/me", headers=auth(ADMIN_TOKEN)).status_code == 200
    assert len(calls) == 1
    Base.metadata.drop_all(app.state.engine)


def test_first_admins_sign_in_once_the_bootstrap_token_is_unset(
    client: TestClient,
    session: Session,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its tokens stop working; what the admins it created set up through sign-ins keeps going."""
    boot = auth(BOOTSTRAP_TOKEN)
    admins = {}
    for name in ("c", "carol"):
        r = client.post(
            "/v1/actors", json={"kind": "human", "name": name, "is_admin": True}, headers=boot
        )
        assert r.status_code == 201, r.text
        admins[name] = r.json()
        link(client, admins[name], f"00u-{name}", by=BOOTSTRAP_TOKEN)
    c, carol = (auth(id_token(f"00u-{n}")) for n in ("c", "carol"))
    approver = client.post(
        "/v1/actors", json={"kind": "human", "name": "b", "is_approver": True}, headers=c
    ).json()
    requester = client.post("/v1/actors", json={"kind": "human", "name": "a"}, headers=carol).json()
    staging = client.post(
        "/v1/systems", json={"name": "stg", "kind": "kubernetes", "environment": "staging"}
    ).json()
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(requester["token"]),
    ).json()
    approve = f"/v1/requests/{req['id']}/approvals"
    yes = {"verdict": "approve"}
    assert client.post(approve, json=yes, headers=auth(approver["token"])).status_code == 403

    ensure_bootstrap_admin(
        session, settings.model_copy(update={"bootstrap_admin_token": None}), oidc=True
    )
    assert "no admin can sign in" not in caplog.text
    for admin in admins.values():
        assert client.get("/v1/actors/me", headers=auth(admin["token"])).status_code == 401
    assert client.get("/v1/actors/me", headers=c).json()["id"] == admins["c"]["id"]
    r = client.post(approve, json=yes, headers=auth(approver["token"]))
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
