import base64
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from weirkey import Client, WeirkeyError, login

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


def test_client_uses_and_refreshes_the_saved_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = Provider(pending=0)
    login.device_login(API, http=http(provider), show=print, sleep=lambda _: None)
    assert login.saved_token(API, http=http(provider)) == FRESH
    assert provider.forms[-1] == {
        "grant_type": "refresh_token",
        "refresh_token": "rt1",
        "client_id": "cid",
    }
    assert login.saved_token(API + "/") == FRESH  # no refresh needed now
    monkeypatch.setenv("WEIRKEY_API_URL", API)
    with Client() as wk:
        assert wk._http.headers["Authorization"] == f"Bearer {FRESH}"


def test_sign_in_is_never_sent_to_another_server(monkeypatch: pytest.MonkeyPatch) -> None:
    login.device_login(API, http=http(Provider(pending=0)), show=print, sleep=lambda _: None)
    assert login.saved_token("https://other.example.com") is None
    monkeypatch.setenv("WEIRKEY_API_URL", "https://other.example.com")
    with pytest.raises(WeirkeyError, match="weirkey login"):
        Client()


def test_api_token_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    login.device_login(API, http=http(Provider(pending=0)), show=print, sleep=lambda _: None)
    monkeypatch.setenv("WEIRKEY_API_URL", API)
    monkeypatch.setenv("WEIRKEY_TOKEN", "wk_abc")
    with Client() as wk:
        assert wk._http.headers["Authorization"] == "Bearer wk_abc"


def test_expired_without_refresh_token(login_file: Path) -> None:
    login_file.parent.mkdir(parents=True)
    login_file.write_text(json.dumps({"api_url": API, "id_token": STALE}))
    with pytest.raises(WeirkeyError, match="expired"):
        login.saved_token(API)


def test_logout(login_file: Path) -> None:
    assert login.logout() is False
    login.device_login(API, http=http(Provider(pending=0)), show=print, sleep=lambda _: None)
    assert login.logout() is True
    assert not login_file.exists()
