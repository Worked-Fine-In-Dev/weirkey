import importlib.util
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from weirkey_server.api.app import create_app
from weirkey_server.config import Settings
from weirkey_server.db import Base

ADMIN_TOKEN = "wk_test_admin_token_0123456789abcdef"

# CI runs these in their own environment, since their dependencies conflict with others in the lock.
collect_ignore = [] if importlib.util.find_spec("dagster") else ["test_dagster.py"]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    url = os.environ.get("WEIRKEY_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'test.db'}"
    return Settings(
        database_url=url,
        bootstrap_admin_token=ADMIN_TOKEN,
        sweep_interval_seconds=0,
        allow_unkeyed_evidence=True,
    )


@pytest.fixture
def app(settings: Settings):  # type: ignore[no-untyped-def]
    app = create_app(settings)
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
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
