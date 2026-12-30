import time
from concurrent.futures import ThreadPoolExecutor

import httpx
from fastapi.testclient import TestClient

from weirkey_server.api.app import create_app
from weirkey_server.config import Settings
from weirkey_server.db import Base
from weirkey_server.oidc import OidcAuth

from .conftest import ADMIN_TOKEN, auth, seed_root_admin

ISSUER = "https://accounts.google.com"


def make_app(settings: Settings, oidc: OidcAuth | None = None, **changes: object):  # type: ignore[no-untyped-def]
    app = create_app(settings.model_copy(update=changes), oidc=oidc)
    Base.metadata.drop_all(app.state.engine)
    Base.metadata.create_all(app.state.engine)
    with app.state.session_factory() as s:
        seed_root_admin(s)
    return app


def discovery(doc: object, status: int = 200) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{ISSUER}/.well-known/openid-configuration"
        return httpx.Response(status, json=doc)

    return httpx.Client(transport=httpx.MockTransport(handler))


def csp(client: TestClient) -> dict[str, str]:
    r = client.get("/ui/")
    assert r.status_code == 200, r.text
    parts = (p.split(" ", 1) for p in r.headers["content-security-policy"].split("; "))
    return {name: value for name, value in parts}


def test_index_runs_only_its_own_files(client: TestClient) -> None:
    r = client.get("/ui/")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/html; charset=utf-8"
    assert '<script type="module" src="main.js"></script>' in r.text
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"
    policy = csp(client)
    assert policy["default-src"] == "'none'"
    assert policy["script-src"] == "'self'"
    assert policy["connect-src"] == "'self'"
    assert policy["frame-ancestors"] == "'none'"


def test_assets_are_served_and_nothing_else(client: TestClient) -> None:
    for name in ("main.js", "api.js", "oidc.js", "logic.js"):
        r = client.get(f"/ui/{name}")
        assert r.status_code == 200, name
        assert r.headers["content-type"] == "text/javascript; charset=utf-8"
        assert r.headers["x-content-type-options"] == "nosniff"
    assert client.get("/ui/style.css").headers["content-type"] == "text/css; charset=utf-8"
    for path in ("/ui/favicon.png", "/favicon.ico"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert r.headers["content-type"] == "image/png"
    for path in ("/ui/missing.js", "/ui/..%2Fapi%2Fapp.py", "/ui/__init__.py"):
        assert client.get(path).status_code == 404, path


def test_root_and_ui_redirect_to_the_ui(client: TestClient) -> None:
    for path in ("/", "/ui"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 307
        assert r.headers["location"] == "ui/"
    assert client.get("/").url.path == "/ui/"


def test_ui_can_be_turned_off(settings: Settings) -> None:
    app = make_app(settings, ui_enabled=False)
    with TestClient(app) as c:
        assert c.get("/ui/").status_code == 404
        assert c.get("/").status_code == 404
        assert c.get("/healthz").status_code == 200


def test_csp_allows_the_provider_for_browser_sign_in(settings: Settings) -> None:
    doc = {
        "issuer": ISSUER,
        "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
        "token_endpoint": "https://oauth2.googleapis.com/token",
    }
    oidc = OidcAuth(ISSUER, "client", http=discovery(doc))
    with TestClient(make_app(settings, oidc)) as c:
        assert oidc.loaded.wait(5)
        assert csp(c)["connect-src"] == (
            "'self' https://accounts.google.com https://oauth2.googleapis.com"
        )


def test_csp_skips_token_endpoints_that_are_not_plain_https_hosts(settings: Settings) -> None:
    for token_endpoint in (
        "http://oauth2.googleapis.com/token",
        "https://evil.example.com; script-src *",
        "https://user@evil.example.com/token",
        "https://[not-a-host/token",
        None,
    ):
        doc = {
            "issuer": ISSUER,
            "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
            "token_endpoint": token_endpoint,
        }
        oidc = OidcAuth(ISSUER, "client", http=discovery(doc))
        with TestClient(make_app(settings, oidc)) as c:
            assert oidc.loaded.wait(5)
            assert csp(c)["connect-src"] == "'self' https://accounts.google.com", token_endpoint


def test_csp_still_serves_the_page_when_discovery_fails(settings: Settings) -> None:
    for oidc in (
        OidcAuth(ISSUER, "client", http=discovery(None, status=503)),
        OidcAuth(ISSUER, "client", http=discovery(["not", "an", "object"])),
    ):
        with TestClient(make_app(settings, oidc)) as c:
            assert csp(c)["connect-src"] == "'self' https://accounts.google.com"


def test_a_slow_provider_does_not_hold_up_page_loads_or_the_api(settings: Settings) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        time.sleep(2)
        return httpx.Response(504)

    oidc = OidcAuth(ISSUER, "client", http=httpx.Client(transport=httpx.MockTransport(handler)))
    with TestClient(make_app(settings, oidc)) as c, ThreadPoolExecutor(22) as pool:
        start = time.monotonic()
        pages = [pool.submit(c.get, "/ui/") for _ in range(20)]
        api = pool.submit(c.get, "/v1/actors/me", headers=auth(ADMIN_TOKEN))
        health = pool.submit(c.get, "/healthz")
        assert api.result().status_code == 200
        assert health.result().status_code == 200
        assert time.monotonic() - start < 0.5
        for page in pages:
            r = page.result()
            assert r.status_code == 200
            assert (
                "connect-src 'self' https://accounts.google.com;"
                in r.headers["content-security-policy"]
            )
        assert time.monotonic() - start < 0.5
    assert len(calls) <= 1
