from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from weirkey_server.auth import issue_token, token_expiry, token_for
from weirkey_server.config import Settings
from weirkey_server.errors import ConflictError, InvalidInputError
from weirkey_server.models import Actor, ApiToken, utcnow

from .conftest import ADMIN_TOKEN, auth


def _days_left(expires_at: str) -> float:
    return (datetime.fromisoformat(expires_at) - utcnow()).total_seconds() / 86400


def test_new_tokens_expire_after_the_default_lifetime(
    client: TestClient,
    make_actor: Any,
) -> None:
    dev = make_actor("dev")
    assert 89.9 < _days_left(dev["token_expires_at"]) <= 90

    r = client.post(f"/v1/actors/{dev['id']}/tokens", json={"expires_in_days": 7})
    assert r.status_code == 201, r.text
    assert 6.9 < _days_left(r.json()["expires_at"]) <= 7

    r = client.post("/v1/actors/me/tokens", headers=auth(r.json()["token"]))
    assert r.status_code == 201, r.text
    assert 89.9 < _days_left(r.json()["expires_at"]) <= 90


def test_token_lifetime_is_capped(client: TestClient, make_actor: Any) -> None:
    dev = make_actor("dev")
    for days in (366, 0):
        r = client.post(f"/v1/actors/{dev['id']}/tokens", json={"expires_in_days": days})
        assert r.status_code == 422, r.text
    body = {"kind": "human", "name": "x", "token_expires_in_days": 400}
    assert client.post("/v1/actors", json=body).status_code == 422
    r = client.post(
        "/v1/actors/me/tokens", json={"expires_in_days": 366}, headers=auth(dev["token"])
    )
    assert r.status_code == 422, r.text
    assert client.get("/v1/actors/me", headers=auth(dev["token"])).status_code == 200


def test_token_ttl_settings() -> None:
    settings = Settings(default_token_ttl_days=30, max_token_ttl_days=30)
    assert token_expiry(settings, None) - utcnow() <= timedelta(days=30)
    with pytest.raises(InvalidInputError):
        token_expiry(settings, 31)
    with pytest.raises(ValidationError):
        Settings(default_token_ttl_days=400)


def test_expired_tokens_stop_working(
    client: TestClient,
    make_actor: Any,
    session: Session,
) -> None:
    dev = make_actor("dev")
    session.execute(
        update(ApiToken)
        .where(ApiToken.actor_id == dev["id"])
        .values(expires_at=utcnow() - timedelta(seconds=1), last_used_at=None)
    )
    session.commit()
    assert client.get("/v1/actors/me", headers=auth(dev["token"])).status_code == 401
    session.expire_all()
    row = session.scalars(select(ApiToken).where(ApiToken.actor_id == dev["id"])).one()
    assert row.last_used_at is None


def test_bootstrap_token_does_not_expire(client: TestClient) -> None:
    tokens = client.get("/v1/actors/me/tokens").json()
    assert [t["expires_at"] for t in tokens] == [None]


def test_token_listing_shows_last_use_but_not_the_token(
    client: TestClient,
    make_actor: Any,
) -> None:
    dev = make_actor("dev")
    issued = client.post(f"/v1/actors/{dev['id']}/tokens").json()["token"]
    before = client.get(f"/v1/actors/{dev['id']}/tokens").json()
    assert len(before) == 2
    assert all(t["last_used_at"] is None for t in before)
    assert all(set(t) & {"token", "token_hash"} == set() for t in before)

    assert client.get("/v1/actors/me", headers=auth(issued)).status_code == 200
    after = client.get(f"/v1/actors/{dev['id']}/tokens").json()
    assert [t["last_used_at"] is not None for t in after] == [False, True]
    mine = client.get("/v1/actors/me/tokens", headers=auth(issued)).json()
    assert [t["id"] for t in mine] == [t["id"] for t in after]

    r = client.get(f"/v1/actors/{dev['id']}/tokens", headers=auth(issued))
    assert r.status_code == 403
    assert client.get("/v1/actors/me/tokens", headers=auth(ADMIN_TOKEN)).status_code == 200


def test_tokens_are_not_minted_from_a_sign_in_that_was_relinked(
    client: TestClient,
    make_actor: Any,
    session: Session,
) -> None:
    dev = session.get(Actor, make_actor("dev")["id"])
    assert dev is not None
    with pytest.raises(ConflictError):
        issue_token(session, dev, dev, expires_at=None, via_external_id="backstage:user:gone")


def test_last_use_is_not_rewritten_when_another_request_just_wrote_it(
    client: TestClient,
    make_actor: Any,
    session: Session,
) -> None:
    dev = session.get(Actor, make_actor("dev")["id"])
    assert dev is not None
    token, row = issue_token(session, dev, dev, expires_at=None)
    session.commit()
    assert row.last_used_at is None
    used_token, used = issue_token(session, dev, dev, expires_at=None)
    session.commit()
    assert token_for(session, used_token) is used
    assert used.last_used_at is not None
    session.commit()
    written_by_other_request = utcnow() - timedelta(seconds=1)
    with session.get_bind().connect() as other_request:
        other_request.execute(
            update(ApiToken)
            .where(ApiToken.id == row.id)
            .values(last_used_at=written_by_other_request)
        )
        other_request.commit()
    set_committed_value(row, "last_used_at", None)  # this request read it before the write

    assert token_for(session, token) is row
    assert row.last_used_at == written_by_other_request
