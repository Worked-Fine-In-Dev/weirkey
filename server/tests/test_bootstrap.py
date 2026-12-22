from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import ADMIN_TOKEN, BOOTSTRAP_TOKEN, auth
from tests.test_api import SCOPE
from tests.test_execution import FakeExecutor
from tests.test_oidc import CLIENT_ID, ISSUER, StaticJWKS, discovery, id_token, make_app
from weirkey_server.auth import actor_for_token, issue_token
from weirkey_server.bootstrap import ensure_bootstrap_admin
from weirkey_server.config import Settings
from weirkey_server.db import Base
from weirkey_server.models import Actor, ActorKind, ApiToken, EvidenceEvent
from weirkey_server.oidc import OidcAuth

ONE = "wk_one_" + "1" * 32
TWO = "wk_two_" + "2" * 32


@pytest.fixture
def client(client: TestClient) -> TestClient:
    """Signed in as the bootstrap admin, with its token still set."""
    client.headers["Authorization"] = f"Bearer {BOOTSTRAP_TOKEN}"
    return client


def test_rotating_bootstrap_token_revokes_old(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(
        session, settings.model_copy(update={"bootstrap_admin_token": SecretStr(ONE)})
    )
    first = actor_for_token(session, ONE)
    assert first is not None and first.is_admin

    ensure_bootstrap_admin(
        session, settings.model_copy(update={"bootstrap_admin_token": SecretStr(TWO)})
    )
    assert actor_for_token(session, ONE) is None
    second = actor_for_token(session, TWO)
    assert second is not None and second.id == first.id


def _with_token(settings: Settings, token: str, name: str = "admin") -> Settings:
    return settings.model_copy(
        update={"bootstrap_admin_token": SecretStr(token), "bootstrap_admin_name": name}
    )


def test_revoked_bootstrap_token_is_rejected(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(session, _with_token(settings, ONE))
    ensure_bootstrap_admin(session, _with_token(settings, TWO))
    ensure_bootstrap_admin(session, _with_token(settings, ONE))
    assert actor_for_token(session, ONE) is None, "a revoked token is never revived"
    assert actor_for_token(session, TWO) is not None


def test_rotation_ignores_other_admins_with_same_name(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(session, _with_token(settings, ONE, name="root"))
    other = Actor(kind=ActorKind.HUMAN, name="ops", is_admin=True)
    session.add(other)
    session.flush()
    other_token = issue_token(session, other, issued_by=other, expires_at=None)[0]
    session.commit()

    ensure_bootstrap_admin(session, _with_token(settings, TWO, name="ops"))
    assert actor_for_token(session, other_token) is not None
    rotated = actor_for_token(session, TWO)
    assert rotated is not None and rotated.id != other.id


def test_short_bootstrap_token_is_refused(settings: Settings) -> None:
    with pytest.raises(ValueError, match="at least 32"):
        Settings(database_url=settings.database_url, bootstrap_admin_token="wk_dev_admin")


def test_unsetting_bootstrap_token_revokes_it(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(session, _with_token(settings, ONE))
    admin = actor_for_token(session, ONE)
    assert admin is not None
    minted = issue_token(session, admin, issued_by=admin, expires_at=None)[0]
    session.commit()

    ensure_bootstrap_admin(session, settings.model_copy(update={"bootstrap_admin_token": None}))
    assert actor_for_token(session, ONE) is None
    assert actor_for_token(session, minted) is None, "every bootstrap admin token is revoked"


def test_unsetting_revokes_relinked_bootstrap_token(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(session, _with_token(settings, ONE))
    admin = actor_for_token(session, ONE)
    assert admin is not None
    admin.external_id = "slack:U0123"
    session.commit()

    ensure_bootstrap_admin(session, settings.model_copy(update={"bootstrap_admin_token": None}))
    assert actor_for_token(session, ONE) is None


def _unset(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(session, settings.model_copy(update={"bootstrap_admin_token": None}))


def test_bootstrap_admin_cannot_rotate_or_mint_itself_tokens(
    client: TestClient, session: Session, settings: Settings
) -> None:
    me = client.get("/v1/actors/me").json()
    rotated = client.post("/v1/actors/me/tokens")
    assert rotated.status_code == 422, rotated.text
    assert client.post(f"/v1/actors/{me['id']}/tokens").status_code == 422
    other = client.post("/v1/actors", json={"name": "ops", "kind": "human", "is_admin": True})
    r = client.post(f"/v1/actors/{me['id']}/tokens", headers=auth(other.json()["token"]))
    assert r.status_code == 422, r.text

    session.expire_all()
    _unset(session, settings)
    assert client.get("/v1/actors/me").status_code == 401


def test_unsetting_revokes_rotated_bootstrap_token(
    client: TestClient, session: Session, settings: Settings
) -> None:
    """Tokens left from before rotation was refused stop working too."""
    me = client.get("/v1/actors/me").json()
    admin = session.get(Actor, me["id"])
    assert admin is not None
    rotated = issue_token(session, admin, issued_by=admin, expires_at=None)[0]
    session.commit()
    assert client.get("/v1/actors/me", headers=auth(rotated)).status_code == 200

    _unset(session, settings)
    assert client.get("/v1/actors/me", headers=auth(rotated)).status_code == 401
    assert client.get("/v1/actors/me").status_code == 401
    revoked = session.scalars(
        select(EvidenceEvent).where(EvidenceEvent.event_type == "token.revoked")
    ).all()
    assert len(revoked) == 2


def test_unsetting_unlinks_bootstrap_admin_sign_in(
    client: TestClient, session: Session, settings: Settings
) -> None:
    me = client.get("/v1/actors/me").json()
    r = client.patch(f"/v1/actors/{me['id']}", json={"external_id": "slack:U0123"})
    assert r.status_code == 422, r.text
    admin = session.get(Actor, me["id"])
    assert admin is not None
    admin.external_id = "slack:U0123"  # linked before linking it was refused
    session.commit()

    _unset(session, settings)
    session.refresh(admin)
    assert admin.external_id is None


def test_bootstrap_admin_cannot_approve(
    client: TestClient,
    session: Session,
    settings: Settings,
    make_actor,  # type: ignore[no-untyped-def]
    staging,  # type: ignore[no-untyped-def]
) -> None:
    puppet = client.post("/v1/actors", json={"name": "b", "kind": "human", "is_admin": True})
    puppet_token = puppet.json()["token"]
    dev = make_actor("dev")
    bot = client.post(
        "/v1/actors",
        json={"kind": "agent", "name": "bot", "owner_id": dev["id"]},
        headers=auth(puppet_token),
    ).json()
    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(bot["token"]),
    ).json()
    assert req["status"] == "pending_approval"
    url = f"/v1/requests/{req['id']}/approvals"

    r = client.post(url, json={"verdict": "approve"})
    assert r.status_code == 403 and "bootstrap admin" in r.json()["detail"], r.text
    lead = make_actor("lead")
    _refused(client.post(url, json={"verdict": "approve"}, headers=auth(lead["token"])))
    _unset(session, settings)
    r = client.post(url, json={"verdict": "approve"}, headers=auth(lead["token"]))
    assert r.status_code == 401, "an admin it created minted lead's token with its own"


def _refused(r: Response) -> None:
    assert r.status_code == 403 and "segregation of duties" in r.json()["detail"], r.text


def _admin(client: TestClient, name: str, headers: dict[str, str] | None = None) -> dict:  # type: ignore[type-arg]
    r = client.post(
        "/v1/actors", json={"name": name, "kind": "human", "is_admin": True}, headers=headers
    )
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def test_bootstrap_admin_requests_cant_be_approved(
    client: TestClient,
    session: Session,
    settings: Settings,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """Not even by an admin it set up through another admin, or one who minted itself a token."""
    req = client.post("/v1/requests", json={"system_id": staging["id"], "scope": SCOPE}).json()
    assert req["status"] == "pending_approval"
    url = f"/v1/requests/{req['id']}/approvals"

    helper = _admin(client, "ops-helper")
    own = client.post(f"/v1/actors/{helper['id']}/tokens", headers=auth(helper["token"]))
    assert own.status_code == 201, own.text
    first = _admin(client, "first")
    nested = _admin(client, "nested", headers=auth(first["token"]))
    for token in (helper["token"], own.json()["token"], nested["token"]):
        r = client.post(url, json={"verdict": "approve"}, headers=auth(token))
        assert r.status_code == 403 and "bootstrap admin" in r.json()["detail"], r.text
    _refused(client.post(url, json={"verdict": "deny"}, headers=auth(nested["token"])))
    _unset(session, settings)
    r = client.post(url, json={"verdict": "deny"}, headers=auth(nested["token"]))
    assert r.status_code == 401, r.text


def test_self_minted_token_keeps_its_issuer(
    client: TestClient,
    session: Session,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """An admin the bootstrap admin set up can't mint itself out of its control."""
    bob = client.post("/v1/actors", json={"name": "bob", "kind": "human"}).json()
    carol = _admin(client, "carol")
    own = client.post(f"/v1/actors/{carol['id']}/tokens", headers=auth(carol["token"]))
    assert own.status_code == 201, own.text
    carol_actor = session.get(Actor, carol["id"])
    assert carol_actor is not None
    legacy = issue_token(session, carol_actor, issued_by=carol_actor, expires_at=None)[0]
    session.commit()  # self-issued before minting for yourself kept the issuer

    req = client.post(
        "/v1/requests",
        json={"system_id": staging["id"], "scope": SCOPE},
        headers=auth(bob["token"]),
    ).json()
    assert req["status"] == "pending_approval"
    url = f"/v1/requests/{req['id']}/approvals"
    for token in (carol["token"], own.json()["token"], legacy):
        r = client.post(url, json={"verdict": "approve"}, headers=auth(token))
        assert r.status_code == 403 and "segregation of duties" in r.json()["detail"], r.text


def test_self_linked_sign_in_keeps_who_set_up_the_caller(
    client: TestClient, session: Session
) -> None:
    root = client.get("/v1/actors/me", headers=auth(ADMIN_TOKEN)).json()
    carol = _admin(client, "carol", headers=auth(ADMIN_TOKEN))
    r = client.patch(
        f"/v1/actors/{carol['id']}",
        json={"external_id": "slack:UCAROL"},
        headers=auth(carol["token"]),
    )
    assert r.status_code == 200, r.text
    linked = session.get(Actor, carol["id"])
    assert linked is not None and linked.external_id_set_by_id == root["id"]


def _human(
    client: TestClient, name: str, headers: dict[str, str] | None = None, approver: bool = False
) -> dict:  # type: ignore[type-arg]
    body = {"name": name, "kind": "human", "is_approver": approver}
    r = client.post("/v1/actors", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def _existing(session: Session, name: str, is_admin: bool = False) -> Actor:
    """An actor nobody in this test set up, such as one made before the bootstrap admin."""
    actor = Actor(kind=ActorKind.HUMAN, name=name, is_admin=is_admin)
    session.add(actor)
    session.commit()
    return actor


def _mint(client: TestClient, actor: Actor) -> str:
    """A new token the bootstrap admin mints for an actor it didn't create."""
    r = client.post(f"/v1/actors/{actor.id}/tokens")
    assert r.status_code == 201, r.text
    return str(r.json()["token"])


def _submit(client: TestClient, staging: dict, token: str) -> str:  # type: ignore[type-arg]
    r = client.post(
        "/v1/requests", json={"system_id": staging["id"], "scope": SCOPE}, headers=auth(token)
    )
    assert r.status_code == 201 and r.json()["status"] == "pending_approval", r.text
    return str(r.json()["id"])


def _approve(client: TestClient, rid: str, token: str) -> Response:
    return client.post(
        f"/v1/requests/{rid}/approvals", json={"verdict": "approve"}, headers=auth(token)
    )


def _collect(client: TestClient, rid: str, token: str) -> Response:
    return client.post(f"/v1/requests/{rid}/credentials", headers=auth(token))


def test_live_bootstrap_admin_counts_behind_an_admin_it_created(
    client: TestClient,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """Admin C, which it created, sets up the approver; it sets up the requester itself."""
    c = _admin(client, "ops-c")
    b = _human(client, "rev-b", headers=auth(c["token"]), approver=True)
    a = _human(client, "svc-a")
    rid = _submit(client, staging, a["token"])
    _refused(_approve(client, rid, b["token"]))


def test_live_bootstrap_admin_counts_behind_a_token_it_minted(
    client: TestClient,
    session: Session,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """A new token for an existing admin it didn't create hands that admin's setups to it."""
    ops = _existing(session, "ops", is_admin=True)
    b = _human(client, "rev-b", headers=auth(_mint(client, ops)), approver=True)
    a = _human(client, "svc-a")
    rid = _submit(client, staging, a["token"])
    _refused(_approve(client, rid, b["token"]))


def test_live_bootstrap_admin_counts_behind_two_admins(
    client: TestClient,
    session: Session,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """carol, which it created, creates admin dave; it mints a token for bob, who asks."""
    carol = _admin(client, "carol")
    dave = _admin(client, "dave", headers=auth(carol["token"]))
    bob = _existing(session, "bob")
    rid = _submit(client, staging, _mint(client, bob))
    _refused(_approve(client, rid, dave["token"]))


def test_live_bootstrap_admin_blocks_approving_and_collecting(
    client: TestClient,
    session: Session,
    settings: Settings,
    app,  # type: ignore[no-untyped-def]
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """It creates "r" and admin "helper"; helper creates approver "lead"."""
    app.state.executors = {"kubernetes": FakeExecutor()}
    r = _human(client, "r")
    helper = _admin(client, "helper")
    lead = _human(client, "lead", headers=auth(helper["token"]), approver=True)
    rid = _submit(client, staging, r["token"])
    _refused(_approve(client, rid, lead["token"]))

    _unset(session, settings)
    assert _approve(client, rid, lead["token"]).status_code == 401
    ensure_bootstrap_admin(session, _with_token(settings, TWO))  # set again
    assert _collect(client, rid, r["token"]).status_code == 401, "set again revives nothing"


def test_bootstrap_admins_tokens_cant_be_revoked_through_the_api(
    client: TestClient,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """Revoking them would leave the tokens it minted working, and stop it counting."""
    root = client.get("/v1/actors/me").json()
    r = _human(client, "r")
    helper = _admin(client, "helper")
    lead = _human(client, "lead", headers=auth(helper["token"]), approver=True)
    rid = _submit(client, staging, r["token"])

    revoked = client.delete(f"/v1/actors/{root['id']}/tokens", headers=auth(helper["token"]))
    assert revoked.status_code == 422 and "unset it" in revoked.json()["detail"], revoked.text
    assert client.get("/v1/actors/me").status_code == 200
    _refused(_approve(client, rid, lead["token"]))


def test_bootstrap_admin_cant_be_disabled_through_the_api(
    client: TestClient,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    root = client.get("/v1/actors/me").json()
    r = _human(client, "r")
    helper = _admin(client, "helper")
    lead = _human(client, "lead", headers=auth(helper["token"]), approver=True)
    rid = _submit(client, staging, r["token"])

    disabled = client.patch(
        f"/v1/actors/{root['id']}", json={"disabled": True}, headers=auth(helper["token"])
    )
    assert disabled.status_code == 422 and "unset it" in disabled.json()["detail"], disabled.text
    assert client.get("/v1/actors/me").status_code == 200
    _refused(_approve(client, rid, lead["token"]))


def test_bootstrap_admin_counts_while_tokens_it_minted_work(
    client: TestClient,
    session: Session,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """Even once its own token is revoked, as the API allowed before."""
    root = client.get("/v1/actors/me").json()
    r = _human(client, "r")
    helper = _admin(client, "helper")
    lead = _human(client, "lead", headers=auth(helper["token"]), approver=True)
    rid = _submit(client, staging, r["token"])
    for token in session.scalars(select(ApiToken).where(ApiToken.actor_id == root["id"])):
        token.revoked = True
    session.commit()

    assert client.get("/v1/actors/me").status_code == 401
    _refused(_approve(client, rid, lead["token"]))


@pytest.fixture
def oidc_client(settings: Settings) -> Iterator[TestClient]:
    """Signed in as the bootstrap admin, on a server with OIDC sign-in."""
    oidc = OidcAuth(ISSUER, CLIENT_ID, jwks=StaticJWKS(), http=discovery(ISSUER, []))
    app = make_app(settings, oidc)
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {BOOTSTRAP_TOKEN}"
        yield c
    Base.metadata.drop_all(app.state.engine)


def test_admins_it_created_cant_link_sign_ins_with_its_tokens(
    oidc_client: TestClient, settings: Settings
) -> None:
    """Sign-ins linked by two admins it created, with the tokens it minted them, would look
    independent once those tokens are revoked: whoever held the bootstrap token could have
    linked both to themselves. Only the bootstrap admin itself links them, and stays their
    linker."""
    client = oidc_client
    a1, a2 = _admin(client, "a1"), _admin(client, "a2")
    created = client.post(
        "/v1/actors",
        json={"name": "r", "kind": "human", "external_id": "oidc:00u-r"},
        headers=auth(a1["token"]),
    )
    assert created.status_code == 422, created.text
    r = _human(client, "r", headers=auth(a1["token"]))
    x = _human(client, "x", headers=auth(a2["token"]), approver=True)
    for who, admin in ((r, a1), (x, a2)):
        url = f"/v1/actors/{who['id']}"
        body = {"external_id": f"oidc:00u-{who['name']}"}
        linked = client.patch(url, json=body, headers=auth(admin["token"]))
        assert linked.status_code == 422, linked.text
        own = client.patch(f"/v1/actors/{admin['id']}", json=body, headers=auth(admin["token"]))
        assert own.status_code == 422, own.text
        assert client.patch(url, json=body).status_code == 200  # the bootstrap admin links it
    staging = client.post(
        "/v1/systems", json={"name": "stg", "kind": "kubernetes", "environment": "staging"}
    ).json()
    rid = _submit(client, staging, id_token("00u-r"))

    with client.app.state.session_factory() as session:  # type: ignore[attr-defined]
        ensure_bootstrap_admin(
            session, settings.model_copy(update={"bootstrap_admin_token": None}), oidc=True
        )
    for admin in (a1, a2):
        assert client.get("/v1/actors/me", headers=auth(admin["token"])).status_code == 401
    _refused(_approve(client, rid, id_token("00u-x")))


def _revoked_for(session: Session, actor_id: str) -> int:
    events = session.scalars(
        select(EvidenceEvent).where(EvidenceEvent.event_type == "token.revoked")
    ).all()
    return sum(1 for e in events if e.actor_id == actor_id)


def test_unsetting_revokes_what_the_bootstrap_admin_issued(
    client: TestClient,
    session: Session,
    settings: Settings,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """It creates requester "r" and admin "helper"; helper creates approver "lead"."""
    r = _human(client, "r")
    helper = _admin(client, "helper")
    lead = _human(client, "lead", headers=auth(helper["token"]), approver=True)
    rid = _submit(client, staging, r["token"])

    _unset(session, settings)
    for who in (r, helper, lead):
        me = client.get("/v1/actors/me", headers=auth(who["token"]))
        assert me.status_code == 401, f"{who['name']}: {me.text}"
    assert [_revoked_for(session, who["id"]) for who in (r, helper, lead)] == [1, 1, 1]
    session.rollback()
    asked = client.post(
        "/v1/requests", json={"system_id": staging["id"], "scope": SCOPE}, headers=auth(r["token"])
    )
    assert asked.status_code == 401, asked.text
    assert _approve(client, rid, lead["token"]).status_code == 401


def test_unsetting_revokes_what_its_admins_issued_with_its_tokens(
    client: TestClient,
    session: Session,
    settings: Settings,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """Admins "a" and "b" it created set up the requester and the approver with the tokens it
    was shown, so their chains don't meet once it's unset."""
    a = _admin(client, "a")
    b = _admin(client, "b")
    requester = _human(client, "req", headers=auth(a["token"]))
    approver = _human(client, "appr", headers=auth(b["token"]), approver=True)
    bot = client.post(
        "/v1/actors",
        json={"kind": "agent", "name": "bot", "owner_id": requester["id"]},
        headers=auth(a["token"]),
    ).json()

    _unset(session, settings)
    for who in (a, b, requester, approver, bot):
        me = client.get("/v1/actors/me", headers=auth(who["token"]))
        assert me.status_code == 401, f"{who['name']}: {me.text}"


def test_unsetting_keeps_tokens_it_did_not_issue(
    client: TestClient,
    session: Session,
    settings: Settings,
) -> None:
    other = client.post(
        "/v1/actors", json={"name": "x", "kind": "human"}, headers=auth(ADMIN_TOKEN)
    ).json()
    _unset(session, settings)
    assert client.get("/v1/actors/me", headers=auth(ADMIN_TOKEN)).status_code == 200
    assert client.get("/v1/actors/me", headers=auth(other["token"])).status_code == 200


def test_unsetting_without_oidc_warns_of_lockout(
    client: TestClient, session: Session, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    _unset(session, settings)
    assert "OIDC sign-in is not configured" in caplog.text
    assert "set WEIRKEY_BOOTSTRAP_ADMIN_TOKEN again" in caplog.text


def test_unsetting_with_no_admin_linked_to_oidc_warns_of_lockout(
    client: TestClient, session: Session, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    _admin(client, "ops")
    ensure_bootstrap_admin(
        session, settings.model_copy(update={"bootstrap_admin_token": None}), oidc=True
    )
    assert "no enabled admin is linked to an OIDC sign-in" in caplog.text


def test_unsetting_with_an_admin_linked_to_oidc_does_not_warn(
    client: TestClient, session: Session, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    linked = client.post(
        "/v1/actors",
        json={"name": "ops", "kind": "human", "is_admin": True, "external_id": "oidc:ops"},
    )
    assert linked.status_code == 201, linked.text
    ensure_bootstrap_admin(
        session, settings.model_copy(update={"bootstrap_admin_token": None}), oidc=True
    )
    assert "no admin can sign in" not in caplog.text


def test_no_bootstrap_admin_no_lockout_warning(
    session: Session, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    _unset(session, settings)
    assert "no admin can sign in" not in caplog.text
