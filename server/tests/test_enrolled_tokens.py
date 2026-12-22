import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from tests.conftest import BOOTSTRAP_TOKEN, auth
from tests.test_bootstrap import _approve, _human, _refused, _submit, _unset
from weirkey.client import new_token
from weirkey_server import cli as serve
from weirkey_server.auth import hash_token
from weirkey_server.bootstrap import ensure_bootstrap_admin
from weirkey_server.config import Settings, get_settings
from weirkey_server.models import ApiToken, EvidenceEvent


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"allow_enrolled_tokens": True})


@pytest.fixture
def client(client: TestClient) -> TestClient:
    """Signed in as the bootstrap admin, with its token still set."""
    client.headers["Authorization"] = f"Bearer {BOOTSTRAP_TOKEN}"
    return client


def _enroll(client: TestClient, name: str, **extra: object) -> tuple[dict, str]:  # type: ignore[type-arg]
    token, digest = new_token()
    body = {"name": name, "kind": "human", "token_sha256": digest, **extra}
    r = client.post("/v1/actors", json=body)
    assert r.status_code == 201, r.text
    return r.json(), token


def _off(settings: Settings) -> Settings:
    return settings.model_copy(update={"allow_enrolled_tokens": False})


def test_enrolling_never_shows_the_token(client: TestClient, session: Session) -> None:
    ops, token = _enroll(client, "ops", is_admin=True)
    assert ops["token"] is None
    me = client.get("/v1/actors/me", headers=auth(token))
    assert me.status_code == 200 and me.json()["id"] == ops["id"]
    row = session.scalars(select(ApiToken).where(ApiToken.actor_id == ops["id"])).one()
    assert row.issued_by_id == ops["id"] and row.enrolled_by_id is not None
    assert row.expires_at is not None, "enrolled tokens expire like any other"


def test_enrolling_is_off_by_default(client: TestClient, app) -> None:  # type: ignore[no-untyped-def]
    assert Settings().allow_enrolled_tokens is False
    app.state.settings = _off(app.state.settings)
    _, digest = new_token()
    r = client.post("/v1/actors", json={"name": "ops", "kind": "human", "token_sha256": digest})
    assert r.status_code == 422 and "WEIRKEY_ALLOW_ENROLLED_TOKENS" in r.text, r.text


def test_enrolling_refuses_agents_and_reused_hashes(client: TestClient) -> None:
    ops, token = _enroll(client, "ops")
    _, digest = new_token()
    agent = {"name": "bot", "kind": "agent", "owner_id": ops["id"], "token_sha256": digest}
    assert client.post("/v1/actors", json=agent).status_code == 422
    again = {"name": "ops2", "kind": "human", "token_sha256": hash_token(token)}
    assert client.post("/v1/actors", json=again).status_code == 409
    bad = {"name": "ops3", "kind": "human", "token_sha256": "not-a-hash"}
    assert client.post("/v1/actors", json=bad).status_code == 422


def test_enrolled_admins_survive_unset_and_approve(
    client: TestClient,
    session: Session,
    settings: Settings,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    """Enrolled admins "a" and "b" set up the requester and the approver after the unset."""
    a, a_token = _enroll(client, "a", is_admin=True)
    b, b_token = _enroll(client, "b", is_admin=True)
    minted = _human(client, "r0")

    _unset(session, settings)
    assert client.get("/v1/actors/me").status_code == 401
    assert client.get("/v1/actors/me", headers=auth(minted["token"])).status_code == 401
    for token in (a_token, b_token):
        assert client.get("/v1/actors/me", headers=auth(token)).status_code == 200

    requester = _human(client, "req", headers=auth(a_token))
    approver = _human(client, "appr", headers=auth(b_token), approver=True)
    rid = _submit(client, staging, requester["token"])
    r = _approve(client, rid, approver["token"])
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text


def test_enrolled_admins_cant_approve_while_bootstrap_token_is_set(
    client: TestClient,
    staging,  # type: ignore[no-untyped-def]
) -> None:
    _, a_token = _enroll(client, "a", is_admin=True)
    _, b_token = _enroll(client, "b", is_admin=True)
    requester = _human(client, "req", headers=auth(a_token))
    approver = _human(client, "appr", headers=auth(b_token), approver=True)
    rid = _submit(client, staging, requester["token"])
    _refused(_approve(client, rid, approver["token"]))


def test_rotated_enrolled_token_stays_enrolled(client: TestClient, session: Session) -> None:
    ops, token = _enroll(client, "ops", is_admin=True)
    rotated = client.post("/v1/actors/me/tokens", headers=auth(token))
    assert rotated.status_code == 201, rotated.text
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 401
    live = session.scalars(
        select(ApiToken).where(ApiToken.actor_id == ops["id"], ApiToken.revoked.is_(False))
    ).one()
    assert live.enrolled_by_id is not None and live.issued_by_id == ops["id"]


def test_turning_enrolled_tokens_off_revokes_them_and_what_they_minted(
    client: TestClient, session: Session, settings: Settings
) -> None:
    ops, token = _enroll(client, "ops", is_admin=True)
    rotated = client.post("/v1/actors/me/tokens", headers=auth(token)).json()["token"]
    helper = _human(client, "helper", headers=auth(rotated))
    other = _human(client, "other")

    ensure_bootstrap_admin(session, _off(settings))
    session.rollback()
    for t in (token, rotated, helper["token"]):
        assert client.get("/v1/actors/me", headers=auth(t)).status_code == 401
    assert client.get("/v1/actors/me", headers=auth(other["token"])).status_code == 200
    reasons = [
        e.payload.get("reason")
        for e in session.scalars(
            select(EvidenceEvent).where(EvidenceEvent.event_type == "token.revoked")
        )
    ]
    assert reasons.count("enrolled tokens off") == 2, "the live enrolled token and helper's"
    assert (
        session.scalars(
            select(ApiToken).where(ApiToken.actor_id == ops["id"], ApiToken.revoked.is_(False))
        ).all()
        == []
    )


def test_lockout_warning_counts_enrolled_admins(
    client: TestClient, session: Session, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    _enroll(client, "ops", is_admin=True)
    with caplog.at_level(logging.WARNING):
        _unset(session, settings)
    assert "no admin can sign in" not in caplog.text


def test_lockout_warning_without_oidc_or_enrolled_admins(
    client: TestClient, session: Session, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    _enroll(client, "viewer")  # not an admin
    with caplog.at_level(logging.WARNING):
        _unset(session, settings)
    assert "no enabled admin holds a live enrolled token" in caplog.text


def test_token_new_prints_a_token_and_its_hash() -> None:
    from typer.testing import CliRunner

    from weirkey.cli import app

    out = CliRunner().invoke(app, ["token", "new"])
    assert out.exit_code == 0, out.output
    lines = dict(line.split(":", 1) for line in out.output.splitlines())
    token, digest = lines["token"].strip(), lines["sha256"].strip()
    assert token.startswith("wk_") and digest == hash_token(token)


def test_downgrading_revokes_enrolled_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alembic import command
    from alembic.config import Config

    url = f"sqlite:///{tmp_path / 'serve.db'}"
    monkeypatch.setenv("WEIRKEY_DATABASE_URL", url)
    cfg = Config()
    cfg.set_main_option("script_location", str(serve.migrations_dir()))
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        command.upgrade(cfg, "a4d8e2c6f1b9")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO actors (id, kind, name, is_admin, is_approver, disabled,"
                    " created_at) VALUES ('ops', 'HUMAN', 'ops', 1, 0, 0, '2026-01-01')"
                )
            )
            for token_id, enrolled_by in [("enrolled", "ops"), ("minted", None)]:
                conn.execute(
                    text(
                        "INSERT INTO api_tokens (id, actor_id, token_hash, issued_by_id,"
                        " enrolled_by_id, revoked, created_at)"
                        " VALUES (:id, 'ops', :id, 'ops', :by, 0, '2026-01-01')"
                    ),
                    {"id": token_id, "by": enrolled_by},
                )
        command.downgrade(cfg, "f7c3a9d2b6e4")
    finally:
        get_settings.cache_clear()
    with engine.connect() as conn:
        revoked = dict(conn.execute(text("SELECT id, revoked FROM api_tokens")).all())
    assert revoked == {"enrolled": 1, "minted": 0}


def test_unset_keeps_an_enrolled_token_when_the_bootstrap_admin_minted_another(
    client: TestClient, session: Session, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    ops, token = _enroll(client, "ops", is_admin=True)
    minted = client.post(f"/v1/actors/{ops['id']}/tokens")
    assert minted.status_code == 201, minted.text
    with caplog.at_level(logging.WARNING):
        _unset(session, settings)
    assert "no admin can sign in" not in caplog.text
    assert client.get("/v1/actors/me", headers=auth(token)).status_code == 200
    assert client.get("/v1/actors/me", headers=auth(minted.json()["token"])).status_code == 401


def test_enrolled_admins_link_sign_ins_but_not_with_a_bootstrap_minted_token(
    client: TestClient,
) -> None:
    """Only its holder ever had an enrolled token, so it links sign-ins like a sign-in would; a
    token the bootstrap admin minted the same admin still can't."""
    ops, token = _enroll(client, "ops", is_admin=True)
    minted = client.post(f"/v1/actors/{ops['id']}/tokens").json()["token"]
    r = _human(client, "r")
    body = {"external_id": "oidc:00u-r"}
    refused = client.patch(f"/v1/actors/{r['id']}", json=body, headers=auth(minted))
    assert refused.status_code == 422, refused.text
    linked = client.patch(f"/v1/actors/{r['id']}", json=body, headers=auth(token))
    assert linked.status_code == 200, linked.text


def test_add_actor_refuses_a_minted_token_when_enrolling() -> None:
    import httpx

    from weirkey.client import Client, WeirkeyError

    older = httpx.MockTransport(
        lambda request: httpx.Response(201, json={"id": "a1", "token": "wk_minted"})
    )
    with (
        Client(http=httpx.Client(base_url="http://localhost", transport=older)) as c,
        pytest.raises(WeirkeyError, match="doesn't support enrollment"),
    ):
        c.add_actor("ops", admin=True, token_sha256="0" * 64)
