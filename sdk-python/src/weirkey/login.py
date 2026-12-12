"""`weirkey login`: sign in with your company's OpenID Connect provider.

Uses the device authorization grant (RFC 8628): you open a URL in any browser and enter a code,
so it works over SSH too. The provider's ID token is saved, readable only by you, in
`~/.weirkey/login.json` (or `WEIRKEY_LOGIN_FILE`), and the CLI sends it when `WEIRKEY_TOKEN`
is unset, refreshing it when it expires.
"""

import base64
import json
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from weirkey.client import WeirkeyError

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
EXPIRY_MARGIN = 60  # refresh a token this many seconds before it expires
OPTIONAL_SCOPES = ("email", "profile", "offline_access")
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def login_file() -> Path:
    return Path(os.environ.get("WEIRKEY_LOGIN_FILE") or Path.home() / ".weirkey" / "login.json")


def claims(id_token: str) -> dict[str, Any]:
    """The token's claims, unverified: only for showing who you are and when it expires."""
    try:
        payload = id_token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise WeirkeyError(f"{resp.request.url} returned {resp.status_code}", resp.status_code)
    return data


def _ok(resp: httpx.Response) -> dict[str, Any]:
    data = _json(resp)
    if not resp.is_success:
        detail = data.get("error_description") or data.get("error") or data.get("detail")
        raise WeirkeyError(f"{resp.request.url} returned {resp.status_code}: {detail}")
    return data


def _check_url(api_url: str) -> None:
    parts = urlsplit(api_url)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOOPBACK):
        raise WeirkeyError(f"sign-in needs an https:// WEIRKEY_API_URL, not {api_url}")


def save(login: dict[str, Any]) -> None:
    """Save a sign-in, readable only by you. Always a new file, never one someone else made."""
    path = login_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")  # 0600, O_EXCL
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({k: v for k, v in login.items() if v is not None}, f)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def device_login(
    api_url: str,
    *,
    http: httpx.Client,
    show: Callable[[str], None],
    client_secret: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Sign in through the provider the Weirkey server at `api_url` trusts. Returns the sign-in
    without saving it: call `save` once the server accepts it."""
    api_url = api_url.rstrip("/")
    _check_url(api_url)
    oidc = _ok(http.get(f"{api_url}/v1/auth/config")).get("oidc")
    if not oidc:
        raise WeirkeyError("this Weirkey server has no OIDC sign-in; ask an admin for an API token")
    issuer, client_id = oidc["issuer"], oidc["client_id"]
    doc = _ok(http.get(f"{issuer.rstrip('/')}/.well-known/openid-configuration"))
    device_endpoint = doc.get("device_authorization_endpoint")
    if not device_endpoint:
        raise WeirkeyError(
            f"{issuer} doesn't offer device sign-in; enable the device authorization grant "
            f"for client {client_id}"
        )
    supported = set(doc.get("scopes_supported") or ())
    scope = " ".join(["openid", *(s for s in OPTIONAL_SCOPES if s in supported)])
    secret = {"client_secret": client_secret} if client_secret else {}
    device = _ok(http.post(device_endpoint, data={"client_id": client_id, "scope": scope}))
    # Google calls it verification_url.
    url = device.get("verification_uri") or device.get("verification_url")
    show(f"Open {url} and enter the code {device['user_code']}")

    form = {
        "grant_type": DEVICE_GRANT,
        "device_code": device["device_code"],
        "client_id": client_id,
    }
    interval = float(device.get("interval", 5))
    deadline = time.monotonic() + float(device.get("expires_in", 600))
    while True:
        if time.monotonic() > deadline:
            raise WeirkeyError("the code expired before you signed in; run `weirkey login` again")
        sleep(interval)
        resp = http.post(doc["token_endpoint"], data=form | secret)
        tokens = _json(resp)
        if resp.is_success:
            break
        error = tokens.get("error")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        raise WeirkeyError(f"sign-in failed: {tokens.get('error_description') or error}")

    if not tokens.get("id_token"):
        raise WeirkeyError(f"{issuer} returned no ID token; is the openid scope allowed?")
    login = {
        "api_url": api_url,
        "issuer": issuer,
        "client_id": client_id,
        "user_claim": oidc.get("user_claim", "sub"),
        "token_endpoint": doc["token_endpoint"],
        "id_token": tokens["id_token"],
        "refresh_token": tokens.get("refresh_token"),
        # Only public clients such as Google's "TVs and limited input devices" need this.
        "client_secret": client_secret,
    }
    return login


def saved_token(api_url: str, *, http: httpx.Client | None = None) -> str | None:
    """The saved ID token for `api_url`, refreshed if it has expired; None if not signed in."""
    path = login_file()
    try:
        login: dict[str, Any] = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise WeirkeyError(f"{path} is unreadable; run `weirkey login` again") from exc
    if login.get("api_url") != api_url.rstrip("/"):
        return None  # never send this server's sign-in to another one
    _check_url(api_url)
    token = str(login["id_token"])
    exp = claims(token).get("exp", 0)
    if exp - EXPIRY_MARGIN > time.time():
        return token
    if not login.get("refresh_token"):
        if exp > time.time():
            return token  # nothing to refresh it with, so use it until it actually expires
        raise WeirkeyError("your sign-in has expired; run `weirkey login` again")
    form = {
        "grant_type": "refresh_token",
        "refresh_token": login["refresh_token"],
        "client_id": login["client_id"],
    }
    if login.get("client_secret"):
        form["client_secret"] = login["client_secret"]
    client = http or httpx.Client(timeout=30)
    try:
        resp = client.post(login["token_endpoint"], data=form)
    except httpx.HTTPError as exc:
        raise WeirkeyError(f"could not refresh your sign-in: {exc}") from exc
    finally:
        if http is None:
            client.close()
    tokens = _json(resp)
    if not resp.is_success or not tokens.get("id_token"):
        raise WeirkeyError("your sign-in has expired; run `weirkey login` again")
    login["id_token"] = tokens["id_token"]
    login["refresh_token"] = tokens.get("refresh_token") or login["refresh_token"]
    save(login)
    return str(login["id_token"])


def logout() -> bool:
    """Delete the saved sign-in. Returns whether there was one."""
    try:
        login_file().unlink()
    except FileNotFoundError:
        return False
    return True
