import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import EntryPoint
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.conftest import ADMIN_TOKEN, auth, seed_root_admin
from weirkey_server import cli, connectors
from weirkey_server.api.app import create_app
from weirkey_server.config import Settings
from weirkey_server.connectors import RUNNERS, Connector, select
from weirkey_server.db import Base

ADMIN = auth(ADMIN_TOKEN)


class AcmeExecutor:
    def __init__(self, settings: Settings, session_factory: Any) -> None:
        self.settings = settings


ACME = EntryPoint("acme", f"{__name__}:AcmeExecutor", connectors.ENTRY_POINT_GROUP)


@contextmanager
def serve(settings: Settings, spec: str | None) -> Iterator[TestClient]:
    with TestClient(make_app(settings, spec)) as client:
        yield client


def make_app(settings: Settings, spec: str | None) -> FastAPI:
    app = create_app(settings.model_copy(update={"connectors": spec}))
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    return app


def test_unset_enables_every_builtin() -> None:
    assert select(None) == [
        Connector("kubernetes"),
        Connector("terraform", tuple(RUNNERS)),
        Connector("argocd"),
        Connector("flux"),
        Connector("ack"),
        Connector("aso"),
        Connector("kcc"),
        Connector("crossplane"),
    ]


def test_select_lists_connectors_and_terraform_runners() -> None:
    spec = "kubernetes, terraform:flux terraform:github-actions,kubernetes"
    assert select(spec, {}) == [
        Connector("kubernetes"),
        Connector("terraform", ("github-actions", "flux")),
    ]
    assert select("terraform:flux,terraform", {}) == [Connector("terraform", tuple(RUNNERS))]
    assert select("", {}) == []


@pytest.mark.parametrize(
    ("spec", "error"),
    [
        ("kubernetes,pulumi", "unknown connector 'pulumi'"),
        ("terraform:jenkinz", "unknown Terraform runner 'jenkinz'"),
        ("ack:eks", "only terraform takes runners"),
    ],
)
def test_select_refuses_unknown_names(spec: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        select(spec, {})


def test_unknown_connector_stops_startup(settings: Settings) -> None:
    with pytest.raises(ValueError, match="unknown connector"):
        create_app(settings.model_copy(update={"connectors": "kubernetes,nope"}))


def test_only_enabled_connectors_get_executors(settings: Settings) -> None:
    app = make_app(settings, "kubernetes,terraform:atlantis")
    assert set(app.state.executors) == {"kubernetes", "terraform"}
    assert set(app.state.executors["terraform"]._runners) == {"atlantis"}


def test_connectors_endpoint_lists_enabled_connectors(settings: Settings) -> None:
    with serve(settings, "kubernetes terraform:github-actions") as client:
        r = client.get("/v1/connectors", headers=ADMIN)
        assert r.status_code == 200
        assert r.json() == [
            {"name": "kubernetes", "runners": None, "package": None, "version": None},
            {"name": "terraform", "runners": ["github-actions"], "package": None, "version": None},
        ]
        assert client.get("/v1/connectors").status_code == 401
        member = {"kind": "human", "name": "dev", "is_approver": False}
        r = client.post("/v1/actors", json=member, headers=ADMIN)
        assert r.status_code == 201, r.text
        assert client.get("/v1/connectors", headers=auth(r.json()["token"])).status_code == 403


def test_systems_of_disabled_connectors_are_refused(settings: Settings) -> None:
    with serve(settings, "kubernetes") as client:
        client.headers.update(ADMIN)
        body = {"environment": "prod", "config": {}}
        r = client.post("/v1/systems", json={**body, "name": "tf", "kind": "terraform"})
        assert r.status_code == 422
        assert "terraform connector is not enabled on this server (enabled: kubernetes)" in r.text
        ok = client.post("/v1/systems", json={**body, "name": "k", "kind": "kubernetes"})
        assert ok.status_code == 201
        tf = {**body, "kind": "terraform", "config": {"runner": "jenkins"}}
        assert client.post("/v1/systems", json={**tf, "name": "j"}).status_code == 422
        # A kind no connector serves can still be asked for and approved, as before.
        other = client.post("/v1/systems", json={**body, "name": "o", "kind": "other"})
        assert other.status_code == 201


def test_systems_of_disabled_terraform_runners_are_refused(settings: Settings) -> None:
    with serve(settings, "terraform:github-actions") as client:
        client.headers.update(ADMIN)
        body = {"kind": "terraform", "environment": "prod"}
        r = client.post("/v1/systems", json={**body, "name": "j", "config": {"runner": "jenkins"}})
        assert r.status_code == 422
        assert r.json()["detail"] == "the Terraform runner jenkins is not enabled on this server"
        listed = {**body, "name": "l", "config": {"runner": ["jenkins"]}}
        assert client.post("/v1/systems", json=listed).status_code == 201
        gh = {**body, "name": "g", "config": {"runner": "github-actions"}}
        assert client.post("/v1/systems", json=gh).status_code == 201


def test_systems_with_non_list_allowlists_are_refused(settings: Settings) -> None:
    with serve(settings, "kubernetes terraform:github-actions") as client:
        client.headers.update(ADMIN)
        k8s = {"kind": "kubernetes", "environment": "staging"}
        tf = {"kind": "terraform", "environment": "staging"}
        cases = [
            (k8s, {"namespace": "shop-apps", "namespaces": "shop-apps"}, "namespaces"),
            (k8s, {"namespaces": ["shop-apps", 1]}, "namespaces"),
            (tf, {"workspace": "payments-staging", "workspaces": "payments-staging"}, "workspaces"),
            (tf, {"workspaces": {"payments-staging": True}}, "workspaces"),
        ]
        for i, (body, config, key) in enumerate(cases):
            r = client.post(
                "/v1/systems", json={**body, "name": f"allowlist-bad{i}", "config": config}
            )
            assert r.status_code == 422
            assert r.json()["detail"].startswith(f"config.{key} must be a list of names")
        names = {s["name"] for s in client.get("/v1/systems").json()}
        assert not names & {f"allowlist-bad{i}" for i in range(len(cases))}
        ok = {"namespace": "shop-apps", "namespaces": ["shop-apps"]}
        assert (
            client.post(
                "/v1/systems", json={**k8s, "name": "allowlist-k8s", "config": ok}
            ).status_code
            == 201
        )
        ws = {"runner": "github-actions", "workspaces": ["payments-staging"]}
        assert (
            client.post(
                "/v1/systems", json={**tf, "name": "allowlist-tf", "config": ws}
            ).status_code
            == 201
        )


def test_terraform_routes_are_off_without_terraform(settings: Settings) -> None:
    with serve(settings, "kubernetes") as client:
        r = client.post("/v1/terraform/runs/claim", json={}, headers={"Authorization": "Bearer x"})
        assert r.status_code == 404


def test_plugin_connectors_load_only_when_listed(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connectors, "plugins", lambda: {"acme": ACME})
    assert "acme" not in make_app(settings, None).state.executors
    app = make_app(settings, "acme")
    assert isinstance(app.state.executors["acme"], AcmeExecutor)
    with TestClient(app) as client:
        assert client.get("/v1/connectors", headers=ADMIN).json()[0]["name"] == "acme"
        body = {"name": "a", "kind": "kubernetes", "environment": "prod", "config": {}}
        assert client.post("/v1/systems", json=body, headers=ADMIN).status_code == 422


def test_disabled_connector_modules_are_not_imported() -> None:
    code = (
        "import sys\n"
        "from weirkey_server.api.app import create_app\n"
        "from weirkey_server.config import Settings\n"
        "create_app(Settings(database_url='sqlite://', connectors='kubernetes',"
        " allow_unkeyed_evidence=True))\n"
        "print(' '.join(sorted(sys.modules)))\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("WEIRKEY_")}
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env
    ).stdout.split()
    assert "weirkey_server.k8s" in out
    loaded = [m for m in out if m.startswith(("weirkey_server.terraform.", "weirkey_server.c"))]
    assert loaded == ["weirkey_server.cli"] * ("weirkey_server.cli" in loaded) + [
        "weirkey_server.config",
        "weirkey_server.connectors",
        "weirkey_server.terraform.pipeline",
    ]
    assert "weirkey_server.gitops" not in out


def test_cli_lists_connectors(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setattr(connectors, "plugins", lambda: {"acme": ACME})
    monkeypatch.setenv("WEIRKEY_CONNECTORS", "kubernetes,terraform:flux")
    cli.main(["connectors"])  # lists, without migrating or serving
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["kubernetes", "enabled"]
    assert lines[1].split() == ["terraform", "enabled", "(runners:", "flux)"]
    assert lines[2].split() == ["argocd", "off"]
    assert lines[3].split() == ["flux", "off"]
    assert lines[4].split() == ["ack", "off"]
    assert lines[-1].split() == ["acme", "off", "[plugin]"]


def test_unset_connectors_logs_a_warning(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    make_app(settings, None)
    assert any(
        r.levelname == "WARNING" and "WEIRKEY_CONNECTORS is not set" in r.getMessage()
        for r in caplog.records
    )
