import importlib.util
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from weirkey_server.api.app import create_app
from weirkey_server.auth import hash_token
from weirkey_server.config import Settings
from weirkey_server.db import Base
from weirkey_server.models import Actor, ActorKind, ApiToken

ADMIN_TOKEN = "wk_test_admin_token_0123456789abcdef"
BOOTSTRAP_TOKEN = "wk_test_bootstrap_token_0123456789abcdef"

# CI runs these in their own environment, since their dependencies conflict with others in the lock.
collect_ignore = [] if importlib.util.find_spec("dagster") else ["test_dagster.py"]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    url = os.environ.get("WEIRKEY_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'test.db'}"
    return Settings(
        database_url=url,
        bootstrap_admin_token=BOOTSTRAP_TOKEN,
        sweep_interval_seconds=0,
        allow_unkeyed_evidence=True,
    )


@pytest.fixture
def app(settings: Settings):  # type: ignore[no-untyped-def]
    app = create_app(settings)
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    yield app
    Base.metadata.drop_all(app.state.engine)


@pytest.fixture
def client(app) -> Iterator[TestClient]:  # type: ignore[no-untyped-def]
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {ADMIN_TOKEN}"
        yield c


@pytest.fixture
def session(app) -> Iterator[Session]:  # type: ignore[no-untyped-def]
    with app.state.session_factory() as s:
        yield s


def seed_root_admin(session: Session) -> Actor:
    """The admin ADMIN_TOKEN signs in as: one nobody else controls, so like the bootstrap admin
    once its token is unset, it is a root of trust and approvals can trace up to it."""
    seeded = session.scalars(select(ApiToken).where(ApiToken.token_hash == hash_token(ADMIN_TOKEN)))
    if (token := seeded.first()) is not None:
        return token.actor
    root = Actor(kind=ActorKind.HUMAN, name="admin", is_admin=True)
    session.add(root)
    session.flush()
    session.add(
        ApiToken(actor_id=root.id, token_hash=hash_token(ADMIN_TOKEN), issued_by_id=root.id)
    )
    session.commit()
    return root


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def make_actor(client: TestClient):  # type: ignore[no-untyped-def]
    def _make(
        name: str, kind: str = "human", owner_id: str | None = None, approver: bool | None = None
    ) -> dict:  # type: ignore[type-arg]
        approver = kind == "human" if approver is None else approver
        body = {"kind": kind, "name": name, "owner_id": owner_id, "is_approver": approver}
        headers = {}
        if kind == "human":
            # Each person is set up by their own admin, so no one admin controls two people.
            setup = {"kind": "human", "name": f"{name}-admin", "is_admin": True}
            r = client.post("/v1/actors", json=setup)
            assert r.status_code == 201, r.text
            headers = auth(r.json()["token"])
        r = client.post("/v1/actors", json=body, headers=headers)
        assert r.status_code == 201, r.text
        return r.json()

    return _make


@pytest.fixture
def staging(client: TestClient) -> dict:  # type: ignore[type-arg]
    r = client.post(
        "/v1/systems",
        json={"name": "staging-cluster", "kind": "kubernetes", "environment": "staging"},
    )
    assert r.status_code == 201, r.text
    return r.json()
