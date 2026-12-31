import json
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from weirkey_server.api.app import create_app
from weirkey_server.config import Settings
from weirkey_server.db import Base
from weirkey_server.oidc import OidcAuth, WorkloadOidcAuth, WorkloadOidcProvider

from .conftest import ADMIN_TOKEN, auth, seed_root_admin
from .test_api import SCOPE

GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
K8S_ISSUER = "https://oidc.eks.us-east-1.amazonaws.com/id/EXAMPLED539D4633E53DE1B716D3041E"
HUMAN_ISSUER = "https://acme.okta.com/oauth2/default"
AUDIENCE = "https://weirkey.example.com"

KEY_A = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY_B = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class StaticJWKS(jwt.PyJWKClient):
    def __init__(self, key: Any, kid: str = "k1") -> None:
        super().__init__("https://jwks.example.com/keys")
        self._key = key
        self._kid = kid

    def fetch_data(self) -> Any:
        jwk = json.loads(RSAAlgorithm.to_jwk(self._key.public_key()))
        return {"keys": [jwk | {"kid": self._kid, "alg": "RS256", "use": "sig"}]}


def make_jwt(
    *,
    issuer: str = GITHUB_ISSUER,
    sub: str = "repo:acme/payments:environment:production",
    aud: str | list[str] = AUDIENCE,
    key: Any = KEY_A,
    alg: str = "RS256",
    kid: str = "k1",
    **overrides: Any,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {"iss": issuer, "sub": sub, "aud": aud, "iat": now, "exp": now + 600}
    claims |= overrides
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


def discovery_client(issuer: str) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": issuer, "jwks_uri": f"{issuer}/keys"})
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def app(settings: Settings):  # type: ignore[no-untyped-def]
    workload = WorkloadOidcAuth(
        [
            WorkloadOidcProvider("github", GITHUB_ISSUER, AUDIENCE, jwks=StaticJWKS(KEY_A)),
            WorkloadOidcProvider("k8s", K8S_ISSUER, AUDIENCE, jwks=StaticJWKS(KEY_B)),
        ]
    )
    human_oidc = OidcAuth(
        HUMAN_ISSUER,
        "0oa-weirkey",
        jwks=StaticJWKS(KEY_A),
        http=discovery_client(HUMAN_ISSUER),
    )
    app = create_app(settings, oidc=human_oidc, workload_oidc=workload)
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    yield app
    Base.metadata.drop_all(app.state.engine)


def test_org_owned_agent_authenticates_with_workload_jwt_and_keeps_sod(
    client: TestClient, make_actor, staging
) -> None:  # type: ignore[no-untyped-def]
    sub = "repo:acme/payments:environment:production"
    # Create org-owned agent (no human owner) linked to GitHub OIDC workload identity.
    ops = client.post("/v1/actors", json={"kind": "human", "name": "ops", "is_admin": True}).json()
    agent = client.post(
        "/v1/actors",
        json={"kind": "agent", "name": "datadog-bits-ai", "external_id": f"workload:github:{sub}"},
        headers=auth(ops["token"]),
    ).json()
    assert agent["owner_id"] is None

    token = make_jwt(issuer=GITHUB_ISSUER, sub=sub)
    r = client.get("/v1/actors/me", headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.json()["id"] == agent["id"]

    # Submit a request using the short-lived workload JWT (no static Weirkey token needed).
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(token),
    )
    assert req.status_code == 201, req.text
    req_id = req.json()["id"]

    # The admin who linked the workload identity is blocked by credential-controller SoD.
    ops_approver = client.patch(f"/v1/actors/{ops['id']}", json={"is_approver": True})
    assert ops_approver.status_code == 200
    assert (
        client.post(
            f"/v1/requests/{req_id}/approvals",
            json={"verdict": "approve"},
            headers=auth(ops["token"]),
        ).status_code
        == 403
    )

    # An independent human approver can approve it.
    approver = make_actor("approver", approver=True)
    r = client.post(
        f"/v1/requests/{req_id}/approvals",
        json={"verdict": "approve"},
        headers=auth(approver["token"]),
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"


def test_human_owned_agent_workload_jwt_is_locked_out_when_owner_disabled(
    client: TestClient, make_actor
) -> None:  # type: ignore[no-untyped-def]
    owner = make_actor("alice")
    sub = "system:serviceaccount:sre:alice-bot"
    bot = client.post(
        "/v1/actors",
        json={
            "kind": "agent",
            "name": "alice-bot",
            "owner_id": owner["id"],
            "external_id": f"workload:k8s:{sub}",
        },
    ).json()
    token = make_jwt(issuer=K8S_ISSUER, sub=sub, key=KEY_B)
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 200

    # Disabling the human owner immediately cuts off the agent's workload JWT too.
    assert client.patch(f"/v1/actors/{owner['id']}", json={"disabled": True}).status_code == 200
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 401

    # Transferring to org-owned restores access (unless the agent itself is disabled).
    assert client.patch(f"/v1/actors/{bot['id']}", json={"owner_id": None}).status_code == 200
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 200
    assert client.patch(f"/v1/actors/{bot['id']}", json={"disabled": True}).status_code == 200
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 401


def test_workload_issuers_are_isolated_and_cannot_impersonate_humans(
    client: TestClient, make_actor
) -> None:  # type: ignore[no-untyped-def]
    sub = "shared-subject"
    client.post(
        "/v1/actors",
        json={"kind": "agent", "name": "k8s-agent", "external_id": f"workload:k8s:{sub}"},
    )
    # A valid JWT from GitHub with the exact same `sub` cannot authenticate as the k8s agent.
    gh_token = make_jwt(issuer=GITHUB_ISSUER, sub=sub, key=KEY_A)
    assert client.get("/v1/actors/me", headers=auth(gh_token)).status_code == 401

    # A human actor with a matching workload external_id can never be logged into via workload JWT.
    human = make_actor("human")
    client.patch(f"/v1/actors/{human['id']}", json={"external_id": "workload:github:human-sub"})
    assert (
        client.get(
            "/v1/actors/me",
            headers=auth(make_jwt(issuer=GITHUB_ISSUER, sub="human-sub", key=KEY_A)),
        ).status_code
        == 401
    )


def test_workload_jwt_rejects_bad_signatures_claims_and_algorithms(client: TestClient) -> None:
    sub = "repo:acme/app:ref:refs/heads/main"
    client.post(
        "/v1/actors",
        json={"kind": "agent", "name": "ci-agent", "external_id": f"workload:github:{sub}"},
    )
    # Wrong signing key
    assert (
        client.get("/v1/actors/me", headers=auth(make_jwt(sub=sub, key=OTHER_KEY))).status_code
        == 401
    )
    # Wrong audience
    assert (
        client.get(
            "/v1/actors/me", headers=auth(make_jwt(sub=sub, aud="https://other.example.com"))
        ).status_code
        == 401
    )
    # Expired token
    assert (
        client.get(
            "/v1/actors/me", headers=auth(make_jwt(sub=sub, exp=int(time.time()) - 10))
        ).status_code
        == 401
    )
    # Multi-audience without matching azp
    assert (
        client.get(
            "/v1/actors/me", headers=auth(make_jwt(sub=sub, aud=[AUDIENCE, "other"]))
        ).status_code
        == 401
    )
    # Multi-audience WITH matching azp succeeds
    assert (
        client.get(
            "/v1/actors/me",
            headers=auth(make_jwt(sub=sub, aud=[AUDIENCE, "other"], azp=AUDIENCE)),
        ).status_code
        == 200
    )
    # Symmetric HS256 token rejected
    hs_token = jwt.encode(
        {"iss": GITHUB_ISSUER, "sub": sub, "aud": AUDIENCE, "exp": int(time.time()) + 600},
        "a" * 32,
        algorithm="HS256",
    )
    assert client.get("/v1/actors/me", headers=auth(hs_token)).status_code == 401
    # SPIFFE-style JWT without `iat` is accepted (exp, iss, aud, sub present)
    assert client.get("/v1/actors/me", headers=auth(make_jwt(sub=sub, iat=None))).status_code == 200


def test_workload_oidc_coexists_with_human_oidc_and_api_tokens(
    client: TestClient, make_actor
) -> None:  # type: ignore[no-untyped-def]
    jane = make_actor("jane")
    client.patch(f"/v1/actors/{jane['id']}", json={"external_id": "oidc:00u-jane"})
    human_jwt = make_jwt(issuer=HUMAN_ISSUER, sub="00u-jane", aud="0oa-weirkey", key=KEY_A)
    assert client.get("/v1/actors/me", headers=auth(human_jwt)).json()["id"] == jane["id"]
    assert client.get("/v1/actors/me", headers=auth(ADMIN_TOKEN)).status_code == 200


def test_workload_oidc_discovery_unavailable_returns_503(settings: Settings) -> None:
    def failing(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    provider = WorkloadOidcProvider(
        "github",
        GITHUB_ISSUER,
        AUDIENCE,
        http=httpx.Client(transport=httpx.MockTransport(failing)),
    )
    app = create_app(settings, workload_oidc=WorkloadOidcAuth([provider]))
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    try:
        with TestClient(app) as client:
            r = client.get("/v1/actors/me", headers=auth(make_jwt(issuer=GITHUB_ISSUER)))
            assert r.status_code == 503
            assert r.headers.get("Retry-After") == "30"
    finally:
        Base.metadata.drop_all(app.state.engine)


def test_verified_workload_succeeds_when_shared_human_oidc_discovery_fails(
    settings: Settings,
) -> None:
    def failing(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    workload = WorkloadOidcAuth(
        [WorkloadOidcProvider("shared", HUMAN_ISSUER, AUDIENCE, jwks=StaticJWKS(KEY_A))]
    )
    human_oidc = OidcAuth(
        HUMAN_ISSUER,
        AUDIENCE,
        http=httpx.Client(transport=httpx.MockTransport(failing)),
    )
    app = create_app(settings, oidc=human_oidc, workload_oidc=workload)
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    try:
        with TestClient(app) as client:
            agent = client.post(
                "/v1/actors",
                json={
                    "kind": "agent",
                    "name": "shared-bot",
                    "external_id": "workload:shared:bot-sub",
                },
                headers=auth(ADMIN_TOKEN),
            ).json()
            token = make_jwt(issuer=HUMAN_ISSUER, sub="bot-sub", aud=AUDIENCE, key=KEY_A)
            r = client.get("/v1/actors/me", headers=auth(token))
            assert r.status_code == 200, r.text
            assert r.json()["id"] == agent["id"]
    finally:
        Base.metadata.drop_all(app.state.engine)


def test_workload_oidc_config_validation() -> None:
    valid = json.dumps(
        [
            {
                "name": "github",
                "issuer": GITHUB_ISSUER,
                "audience": AUDIENCE,
                "jwks_uri": "https://token.actions.githubusercontent.com/.well-known/jwks",
            }
        ]
    )
    parsed = WorkloadOidcAuth.from_json(valid)
    assert len(parsed.providers) == 1
    assert parsed.providers[0].loaded.is_set()

    for bad in [
        "not-json",
        "{}",
        json.dumps([{"name": "Bad Name", "issuer": GITHUB_ISSUER, "audience": AUDIENCE}]),
        json.dumps([{"name": "gh", "issuer": "http://insecure.example", "audience": AUDIENCE}]),
        json.dumps(
            [
                {
                    "name": "gh",
                    "issuer": GITHUB_ISSUER,
                    "audience": AUDIENCE,
                    "jwks_uri": "http://insecure.example/jwks",
                }
            ]
        ),
        json.dumps([{"name": "gh", "issuer": GITHUB_ISSUER, "audience": AUDIENCE, "extra": 1}]),
        json.dumps(
            [
                {"name": "dup", "issuer": GITHUB_ISSUER, "audience": AUDIENCE},
                {"name": "dup", "issuer": K8S_ISSUER, "audience": AUDIENCE},
            ]
        ),
        json.dumps(
            [
                {"name": "a", "issuer": GITHUB_ISSUER, "audience": AUDIENCE},
                {"name": "b", "issuer": GITHUB_ISSUER, "audience": AUDIENCE},
            ]
        ),
    ]:
        with pytest.raises(ValueError):
            WorkloadOidcAuth.from_json(bad)


def test_shared_issuer_workload_discovery_failure_still_allows_cached_human_oidc(
    settings: Settings,
) -> None:
    def failing(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("workload discovery unreachable")

    shared = "https://shared.example.com"
    human_oidc = OidcAuth(shared, "0oa-weirkey", user_claim="email", jwks=StaticJWKS(KEY_A))
    human_oidc._doc = {"issuer": shared}
    workload_oidc = WorkloadOidcAuth(
        [
            WorkloadOidcProvider(
                "shared",
                shared,
                AUDIENCE,
                http=httpx.Client(transport=httpx.MockTransport(failing)),
            )
        ]
    )
    app = create_app(settings, oidc=human_oidc, workload_oidc=workload_oidc)
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    try:
        with TestClient(app) as client:
            client.headers["Authorization"] = f"Bearer {ADMIN_TOKEN}"
            jane = client.post("/v1/actors", json={"kind": "human", "name": "jane"}).json()
            client.patch(f"/v1/actors/{jane['id']}", json={"external_id": "oidc:jane@example.com"})
            human_jwt = make_jwt(
                issuer=shared,
                sub="00u-jane",
                aud="0oa-weirkey",
                key=KEY_A,
                email="jane@example.com",
                email_verified=True,
            )
            r = client.get("/v1/actors/me", headers=auth(human_jwt))
            assert r.status_code == 200
            assert r.json()["id"] == jane["id"]

            # A human-only token whose audience does not match the workload provider must still
            # succeed even if the same JWT sub is linked to an enabled workload agent.
            client.post(
                "/v1/actors",
                json={
                    "kind": "agent",
                    "name": "jane-bot",
                    "external_id": "workload:shared:00u-jane",
                },
            )
            r = client.get("/v1/actors/me", headers=auth(human_jwt))
            assert r.status_code == 200
            assert r.json()["id"] == jane["id"]
    finally:
        Base.metadata.drop_all(app.state.engine)

    # When both verifiers accept the same audience and the subject is linked to both actors,
    # workload discovery failure must return 503 instead of switching identity to the human.
    human_same_aud = OidcAuth(shared, AUDIENCE, user_claim="email", jwks=StaticJWKS(KEY_A))
    human_same_aud._doc = {"issuer": shared}
    workload_same_aud = WorkloadOidcAuth(
        [
            WorkloadOidcProvider(
                "shared",
                shared,
                AUDIENCE,
                http=httpx.Client(transport=httpx.MockTransport(failing)),
            )
        ]
    )
    app2 = create_app(settings, oidc=human_same_aud, workload_oidc=workload_same_aud)
    Base.metadata.drop_all(app2.state.engine)
    Base.metadata.create_all(app2.state.engine)
    with app2.state.session_factory() as s:
        seed_root_admin(s)
    try:
        with TestClient(app2) as client:
            client.headers["Authorization"] = f"Bearer {ADMIN_TOKEN}"
            jane = client.post("/v1/actors", json={"kind": "human", "name": "jane"}).json()
            client.patch(f"/v1/actors/{jane['id']}", json={"external_id": "oidc:jane@example.com"})
            client.post(
                "/v1/actors",
                json={
                    "kind": "agent",
                    "name": "jane-bot",
                    "external_id": "workload:shared:00u-jane",
                },
            )
            dual_jwt = make_jwt(
                issuer=shared,
                sub="00u-jane",
                aud=AUDIENCE,
                key=KEY_A,
                email="jane@example.com",
                email_verified=True,
            )
            r = client.get("/v1/actors/me", headers=auth(dual_jwt))
            assert r.status_code == 503
    finally:
        Base.metadata.drop_all(app2.state.engine)
