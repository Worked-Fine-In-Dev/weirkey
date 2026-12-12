import base64
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from weirkey import Client, WeirkeyError, cli, login

API = "https://weirkey.example.com"
ISSUER = "https://acme.okta.com/oauth2/default"


def fake_jwt(**claims: Any) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"e30.{body}.sig"


FRESH = fake_jwt(sub="00u-jane", exp=int(time.time()) + 3600)
STALE = fake_jwt(sub="00u-jane", exp=int(time.time()) - 10)


@pytest.fixture(autouse=True)
def login_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home" / ".weirkey" / "login.json"
    monkeypatch.setenv("WEIRKEY_LOGIN_FILE", str(path))
    monkeypatch.delenv("WEIRKEY_TOKEN", raising=False)
    return path


class Provider:
    def __init__(self, pending: int = 1, scopes: tuple[str, ...] = ("openid", "offline_access")):
        self.pending = pending
        self.scopes = scopes
        self.forms: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{API}/v1/auth/config":
            oidc = {"issuer": ISSUER, "client_id": "cid", "user_claim": "sub"}
            return httpx.Response(200, json={"oidc": oidc})
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "device_authorization_endpoint": f"{ISSUER}/v1/device/authorize",
                    "token_endpoint": f"{ISSUER}/v1/token",
                    "scopes_supported": list(self.scopes),
                },
            )
        form = dict(httpx.QueryParams(request.content.decode()))
        self.forms.append(form)
        if url.endswith("/device/authorize"):
            return httpx.Response(
                200,
                json={
                    "device_code": "dc",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://acme.okta.com/activate",
                    "interval": 1,
                    "expires_in": 600,
                },
            )
        if form["grant_type"] == login.DEVICE_GRANT:
            if self.pending:
                self.pending -= 1
                return httpx.Response(400, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"id_token": STALE, "refresh_token": "rt1"})
        if form["grant_type"] == "refresh_token":
            return httpx.Response(200, json={"id_token": FRESH, "refresh_token": "rt2"})
        return httpx.Response(400, json={"error": "invalid_request"})


def http(provider: Provider) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(provider))


def test_device_login_saves_a_private_file(login_file: Path) -> None:
    provider, shown, slept = Provider(), [], []
    saved = login.device_login(API, http=http(provider), show=shown.append, sleep=slept.append)
    assert not login_file.exists()  # saved only once the server accepts it
    login_file.parent.mkdir(mode=0o700, parents=True)
    login_file.write_text("{}")
    login_file.chmod(0o644)  # an existing file is replaced, never reused
    login.save(saved)
    assert shown == ["Open https://acme.okta.com/activate and enter the code ABCD-EFGH"]
    assert slept == [1.0, 1.0]
    assert provider.forms[0] == {"client_id": "cid", "scope": "openid offline_access"}
    assert saved["id_token"] == STALE
    assert stat.S_IMODE(os.stat(login_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(login_file.parent).st_mode) == 0o700
    assert json.loads(login_file.read_text())["refresh_token"] == "rt1"


def test_slow_down_and_denial(login_file: Path) -> None:
    class Denies(Provider):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if str(request.url).endswith("/v1/token"):
                self.pending += 1
                if self.pending == 2:
                    return httpx.Response(400, json={"error": "slow_down"})
                return httpx.Response(400, json={"error": "access_denied"})
            return super().__call__(request)

    slept: list[float] = []
    with pytest.raises(WeirkeyError, match="access_denied"):
        login.device_login(API, http=http(Denies(pending=1)), show=print, sleep=slept.append)
    assert slept == [1.0, 6.0]
    assert not login_file.exists()


def test_server_without_oidc() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"oidc": None})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(WeirkeyError, match="no OIDC sign-in"):
        login.device_login(API, http=client, show=print, sleep=lambda _: None)


def sign_in(provider: Provider | None = None) -> None:
    provider = provider or Provider(pending=0)
    login.save(login.device_login(API, http=http(provider), show=print, sleep=lambda _: None))


def bearer(wk: Client) -> str:
    request = next(wk._http.auth.auth_flow(httpx.Request("GET", API)))
    return request.headers["Authorization"]


def test_cli_uses_and_refreshes_the_saved_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = Provider(pending=0)
    sign_in(provider)
    assert login.saved_token(API, http=http(provider)) == FRESH
    assert provider.forms[-1] == {
        "grant_type": "refresh_token",
        "refresh_token": "rt1",
        "client_id": "cid",
    }
    assert login.saved_token(API + "/") == FRESH  # no refresh needed now
    monkeypatch.setenv("WEIRKEY_API_URL", API)
    with cli.make_client() as wk:
        assert bearer(wk) == f"Bearer {FRESH}"


def test_sdk_and_agents_never_use_the_saved_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    sign_in()
    monkeypatch.setenv("WEIRKEY_API_URL", API)
    with pytest.raises(WeirkeyError, match="WEIRKEY_TOKEN"):
        Client()  # what the MCP server and agent integrations use


def test_sign_in_is_never_sent_to_another_server(monkeypatch: pytest.MonkeyPatch) -> None:
    sign_in()
    assert login.saved_token("https://other.example.com") is None
    monkeypatch.setenv("WEIRKEY_API_URL", "https://other.example.com")
    with pytest.raises(WeirkeyError, match="weirkey login"):
        cli.make_client()


def test_sign_in_needs_https(login_file: Path) -> None:
    with pytest.raises(WeirkeyError, match="https"):
        login.device_login("http://weirkey.example.com", http=http(Provider()), show=print)
    login_file.parent.mkdir(parents=True)
    login_file.write_text(json.dumps({"api_url": "http://weirkey.example.com", "id_token": FRESH}))
    with pytest.raises(WeirkeyError, match="https"):
        login.saved_token("http://weirkey.example.com")
    login_file.write_text(json.dumps({"api_url": "http://localhost:8000", "id_token": FRESH}))
    assert login.saved_token("http://localhost:8000") == FRESH


def test_api_token_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    sign_in()
    monkeypatch.setenv("WEIRKEY_API_URL", API)
    monkeypatch.setenv("WEIRKEY_TOKEN", "wk_abc")
    with cli.make_client() as wk:
        assert bearer(wk) == "Bearer wk_abc"


def test_rejected_login_keeps_the_previous_sign_in(
    login_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in()
    before = login_file.read_text()
    other = {"api_url": "https://other.example.com", "id_token": FRESH, "user_claim": "sub"}
    monkeypatch.setattr(login, "device_login", lambda *a, **k: other)

    def unlinked(self: Client) -> None:
        raise WeirkeyError("401: missing or invalid token", 401)

    monkeypatch.setattr(Client, "whoami", unlinked)
    monkeypatch.setenv("WEIRKEY_API_URL", "https://other.example.com")
    result = CliRunner().invoke(cli.app, ["login"])
    assert result.exit_code == 1 and "no Weirkey actor is linked" in result.output
    assert login_file.read_text() == before


def test_expired_without_refresh_token(login_file: Path) -> None:
    login_file.parent.mkdir(parents=True)
    ending = fake_jwt(sub="00u-jane", exp=int(time.time()) + 30)
    login_file.write_text(json.dumps({"api_url": API, "id_token": ending}))
    assert login.saved_token(API) == ending  # in its last minute, but still valid
    login_file.write_text(json.dumps({"api_url": API, "id_token": STALE}))
    with pytest.raises(WeirkeyError, match="expired"):
        login.saved_token(API)


def test_logout(login_file: Path) -> None:
    assert login.logout() is False
    sign_in()
    assert login.logout() is True
    assert not login_file.exists()
