import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.conftest import auth
from tests.test_api import SCOPE
from weirkey_server.auth import actor_for_token, issue_token
from weirkey_server.bootstrap import ensure_bootstrap_admin
from weirkey_server.config import Settings
from weirkey_server.models import Actor, ActorKind, EvidenceEvent

ONE = "wk_one_" + "1" * 32
TWO = "wk_two_" + "2" * 32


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
    r = client.post(url, json={"verdict": "approve"}, headers=auth(lead["token"]))
    assert r.status_code == 200, r.text


def _admin(client: TestClient, name: str, headers: dict[str, str] | None = None) -> dict:  # type: ignore[type-arg]
    r = client.post(
        "/v1/actors", json={"name": name, "kind": "human", "is_admin": True}, headers=headers
    )
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def test_bootstrap_admin_requests_cant_be_approved(
    client: TestClient,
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
    r = client.post(url, json={"verdict": "deny"}, headers=auth(nested["token"]))
    assert r.status_code == 200 and r.json()["status"] == "denied", r.text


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
    me = client.get("/v1/actors/me").json()
    carol = _admin(client, "carol")
    r = client.patch(
        f"/v1/actors/{carol['id']}",
        json={"external_id": "slack:UCAROL"},
        headers=auth(carol["token"]),
    )
    assert r.status_code == 200, r.text
    linked = session.get(Actor, carol["id"])
    assert linked is not None and linked.external_id_set_by_id == me["id"]
