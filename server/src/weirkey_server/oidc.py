"""Sign-in with an OpenID Connect provider such as Okta, Microsoft Entra ID or Google.

A person signs in with the provider (`weirkey login` or the web UI) and sends the ID token it
issued to Weirkey's client ID as their bearer token. Weirkey checks the token's signature against
the provider's published keys, its issuer, audience and expiry, then acts as the human actor
whose `external_id` is `oidc:<value of the configured claim>`.
"""

import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from weirkey_server.auth import is_disabled
from weirkey_server.models import Actor, ActorKind

log = logging.getLogger(__name__)

# Asymmetric only: a symmetric algorithm would let anyone holding the key forge tokens.
ALGORITHMS = frozenset(
    {"ES256", "ES384", "ES512", "RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "EdDSA"}
)

# Claims the provider sets and users can't edit: `sub`, Entra ID's `oid`, and `email` once the
# provider has verified it. Others, such as `preferred_username`, would let a user rename
# themselves into a colleague.
USER_CLAIMS = frozenset({"sub", "oid", "email"})


# Only plain hosts go into the web UI's Content-Security-Policy, so a provider can't inject one.
_HOST = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")


def _origin(url: object) -> str | None:
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    try:
        netloc = urlsplit(url).netloc
    except ValueError:
        return None
    return f"https://{netloc}" if _HOST.fullmatch(netloc) else None


def external_id(value: str) -> str:
    """The `external_id` an actor needs so Weirkey knows which provider user it is."""
    return f"oidc:{value}"


WORKLOAD_ISSUER_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def workload_external_id(provider: str, sub: str) -> str:
    """The `external_id` an agent actor needs so Weirkey knows which workload identity it is."""
    return f"workload:{provider}:{sub}"


class DiscoveryUnavailable(Exception):
    """The provider's OpenID configuration isn't loaded and can't be fetched right now."""


class OidcAuth:
    def __init__(
        self,
        issuer: str,
        client_id: str,
        user_claim: str = "sub",
        *,
        jwks: jwt.PyJWKClient | None = None,
        http: httpx.Client | None = None,
        retry_after: float = 30.0,
    ) -> None:
        if not issuer.startswith("https://"):
            raise ValueError("WEIRKEY_OIDC_ISSUER must be an https:// URL")
        if user_claim not in USER_CLAIMS:
            raise ValueError(
                f"WEIRKEY_OIDC_USER_CLAIM must be one of {', '.join(sorted(USER_CLAIMS))}, "
                f"not {user_claim!r}"
            )
        # Compared exactly with the token's `iss`, so keep any trailing slash the provider uses.
        self.issuer = issuer
        self.client_id = client_id
        self.user_claim = user_claim
        self._jwks = jwks
        self._doc: dict[str, Any] | None = None
        self._http = http
        self._retry_after = retry_after
        self._retry_at = 0.0
        # Only the thread fetching the document holds this; others never wait for it.
        self._fetching = threading.Lock()
        self.loaded = threading.Event()

    def _download(self) -> tuple[dict[str, Any], jwt.PyJWKClient | None]:
        url = f"{self.issuer.rstrip('/')}/.well-known/openid-configuration"
        http = self._http or httpx.Client(timeout=10)
        try:
            resp = http.get(url)
            resp.raise_for_status()
            doc = resp.json()
        finally:
            if self._http is None:
                http.close()
        if not isinstance(doc, dict):
            raise ValueError(f"{url} isn't a JSON object")
        if doc.get("issuer") != self.issuer:
            raise ValueError(f"{url} names issuer {doc.get('issuer')!r}")
        if self._jwks is not None:
            return doc, None
        jwks_uri = str(doc.get("jwks_uri"))
        if not jwks_uri.startswith("https://"):
            raise ValueError(f"{self.issuer} has a jwks_uri that isn't https://")
        return doc, jwt.PyJWKClient(jwks_uri, lifespan=300, timeout=10)

    def _fetch(self) -> None:
        """Load the provider's OpenID configuration once.

        Raises DiscoveryUnavailable without waiting while another thread is fetching it, or
        for `retry_after` seconds after a failed fetch, so a slow or broken provider ties up
        at most one thread at a time.
        """
        if self._doc is not None:
            return
        if time.monotonic() < self._retry_at:
            raise DiscoveryUnavailable(f"{self.issuer} failed recently; retrying later")
        if not self._fetching.acquire(blocking=False):
            raise DiscoveryUnavailable(f"{self.issuer} is being fetched")
        try:
            if self._doc is not None:
                return
            try:
                doc, jwks = self._download()
            except (httpx.HTTPError, ValueError) as exc:
                self._retry_at = time.monotonic() + self._retry_after
                log.warning("could not read the OIDC configuration of %s: %s", self.issuer, exc)
                raise DiscoveryUnavailable(str(exc)) from exc
            if jwks is not None:
                self._jwks = jwks
            self._doc = doc
            self.loaded.set()
        finally:
            self._fetching.release()

    def start(self) -> threading.Event:
        """Fetch the configuration in the background, retrying until it loads or the returned
        event is set, so serving the web UI never has to."""
        stop = threading.Event()

        def loop() -> None:
            while self._doc is None and not stop.is_set():
                try:
                    self._fetch()
                except DiscoveryUnavailable:
                    stop.wait(max(self._retry_at - time.monotonic(), 1.0))

        threading.Thread(target=loop, name="weirkey-oidc-discovery", daemon=True).start()
        return stop

    def _keys(self) -> jwt.PyJWKClient:
        if self._jwks is None:
            self._fetch()
        if self._jwks is None:
            raise DiscoveryUnavailable(f"{self.issuer} has no signing keys loaded")
        return self._jwks

    def browser_origins(self) -> list[str]:
        """Origins the web UI calls to sign in: the issuer, and its token endpoint's once the
        configuration has loaded. Never fetches anything."""
        origins = [o for o in (_origin(self.issuer),) if o]
        doc = self._doc
        token = _origin(doc.get("token_endpoint")) if doc else None
        if token and token not in origins:
            origins.append(token)
        return origins

    def subject(self, token: str) -> str | None:
        """The verified value of the user claim, or None for any other token.

        Raises DiscoveryUnavailable for a JWT while the provider's configuration can't be
        loaded, so callers can tell "try again" from "not a valid token".
        """
        try:
            jwt.get_unverified_header(token)  # not a JWT: fail before fetching any keys
            key = self._keys().get_signing_key_from_jwt(token)
            if key.algorithm_name not in ALGORITHMS:
                return None
            claims = jwt.decode(
                token,
                key.key,
                algorithms=[key.algorithm_name],
                audience=self.client_id,
                issuer=self.issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWKClientConnectionError:
            log.warning("could not fetch signing keys for OIDC issuer %s", self.issuer)
            return None
        except jwt.PyJWTError:
            return None
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.warning("could not read the signing keys of %s: %s", self.issuer, exc)
            return None
        aud = claims["aud"]
        # OpenID Connect Core 3.1.3.7: with several audiences, it must have been issued to us.
        if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != self.client_id:
            return None
        # Some providers let users set an unverified email, which would let them claim anyone's.
        if self.user_claim == "email" and claims.get("email_verified") is not True:
            return None
        value = claims.get(self.user_claim)
        return value if isinstance(value, str) and value else None

    def actor_for(self, session: Session, value: str) -> Actor | None:
        """The enabled human actor linked to a verified provider user."""
        actor = session.scalars(
            select(Actor).where(Actor.external_id == external_id(value))
        ).first()
        if actor is None or actor.kind is not ActorKind.HUMAN or actor.disabled:
            return None
        return actor


class WorkloadOidcProvider:
    """One trusted OIDC workload issuer (GitHub Actions, Kubernetes, SPIFFE, cloud/vendor AI)."""

    def __init__(
        self,
        name: str,
        issuer: str,
        audience: str,
        *,
        jwks_uri: str | None = None,
        jwks: jwt.PyJWKClient | None = None,
        http: httpx.Client | None = None,
        retry_after: float = 30.0,
    ) -> None:
        if not WORKLOAD_ISSUER_NAME.fullmatch(name):
            raise ValueError(
                f"workload OIDC issuer name {name!r} must match [a-z0-9][a-z0-9._-]{{0,63}}"
            )
        if not issuer.startswith("https://"):
            raise ValueError(f"workload OIDC issuer {name!r} must be an https:// URL")
        if not audience:
            raise ValueError(f"workload OIDC issuer {name!r} must set a non-empty audience")
        if jwks_uri is not None and not jwks_uri.startswith("https://"):
            raise ValueError(f"workload OIDC issuer {name!r} jwks_uri must be an https:// URL")
        self.name = name
        self.issuer = issuer
        self.audience = audience
        self._jwks_uri = jwks_uri
        self._jwks = jwks or (
            jwt.PyJWKClient(jwks_uri, lifespan=300, timeout=10) if jwks_uri else None
        )
        self._doc: dict[str, Any] | None = {} if (jwks is not None or jwks_uri) else None
        self._http = http
        self._retry_after = retry_after
        self._retry_at = 0.0
        self._fetching = threading.Lock()
        self.loaded = threading.Event()
        if self._doc is not None:
            self.loaded.set()

    def _download(self) -> tuple[dict[str, Any], jwt.PyJWKClient | None]:
        url = f"{self.issuer.rstrip('/')}/.well-known/openid-configuration"
        http = self._http or httpx.Client(timeout=10)
        try:
            resp = http.get(url)
            resp.raise_for_status()
            doc = resp.json()
        finally:
            if self._http is None:
                http.close()
        if not isinstance(doc, dict):
            raise ValueError(f"{url} isn't a JSON object")
        if doc.get("issuer") != self.issuer:
            raise ValueError(f"{url} names issuer {doc.get('issuer')!r}")
        if self._jwks is not None:
            return doc, None
        jwks_uri = str(doc.get("jwks_uri"))
        if not jwks_uri.startswith("https://"):
            raise ValueError(f"{self.issuer} has a jwks_uri that isn't https://")
        return doc, jwt.PyJWKClient(jwks_uri, lifespan=300, timeout=10)

    def _fetch(self) -> None:
        if self._doc is not None:
            return
        if time.monotonic() < self._retry_at:
            raise DiscoveryUnavailable(f"{self.issuer} failed recently; retrying later")
        if not self._fetching.acquire(blocking=False):
            raise DiscoveryUnavailable(f"{self.issuer} is being fetched")
        try:
            if self._doc is not None:
                return
            try:
                doc, jwks = self._download()
            except (httpx.HTTPError, ValueError) as exc:
                self._retry_at = time.monotonic() + self._retry_after
                log.warning(
                    "could not read the workload OIDC configuration of %s: %s", self.issuer, exc
                )
                raise DiscoveryUnavailable(str(exc)) from exc
            if jwks is not None:
                self._jwks = jwks
            self._doc = doc
            self.loaded.set()
        finally:
            self._fetching.release()

    def start(self, stop: threading.Event) -> None:
        if self._doc is not None:
            return

        def loop() -> None:
            while self._doc is None and not stop.is_set():
                try:
                    self._fetch()
                except DiscoveryUnavailable:
                    stop.wait(max(self._retry_at - time.monotonic(), 1.0))

        threading.Thread(
            target=loop, name=f"weirkey-workload-oidc-{self.name}", daemon=True
        ).start()

    def _keys(self) -> jwt.PyJWKClient:
        if self._jwks is None:
            self._fetch()
        if self._jwks is None:
            raise DiscoveryUnavailable(f"{self.issuer} has no signing keys loaded")
        return self._jwks

    def subject(self, token: str) -> str | None:
        try:
            key = self._keys().get_signing_key_from_jwt(token)
            if key.algorithm_name not in ALGORITHMS:
                return None
            claims = jwt.decode(
                token,
                key.key,
                algorithms=[key.algorithm_name],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWKClientConnectionError:
            log.warning("could not fetch signing keys for workload OIDC issuer %s", self.issuer)
            return None
        except jwt.PyJWTError:
            return None
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.warning("could not read the signing keys of %s: %s", self.issuer, exc)
            return None
        aud = claims["aud"]
        if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != self.audience:
            return None
        sub = claims.get("sub")
        return sub if isinstance(sub, str) and sub else None


class WorkloadOidcAuth:
    """Federated OIDC / JWT workload authentication for `agent` actors."""

    def __init__(self, providers: list[WorkloadOidcProvider]) -> None:
        by_name: dict[str, WorkloadOidcProvider] = {}
        by_issuer: dict[str, WorkloadOidcProvider] = {}
        for provider in providers:
            if provider.name in by_name:
                raise ValueError(f"duplicate workload OIDC issuer name: {provider.name!r}")
            if provider.issuer in by_issuer:
                raise ValueError(f"duplicate workload OIDC issuer URL: {provider.issuer!r}")
            by_name[provider.name] = provider
            by_issuer[provider.issuer] = provider
        self.providers = list(providers)
        self._by_name = by_name
        self._by_issuer = by_issuer

    def issuer_for(self, name: str) -> str | None:
        provider = self._by_name.get(name)
        return provider.issuer if provider is not None else None

    def provider_for_issuer(self, issuer: str) -> str | None:
        provider = self._by_issuer.get(issuer)
        return provider.name if provider is not None else None

    @staticmethod
    def unverified_subject(token: str) -> str | None:
        try:
            claims = jwt.decode(
                token,
                options={"verify_signature": False, "verify_exp": False},
            )
        except jwt.PyJWTError:
            return None
        sub = claims.get("sub") if isinstance(claims, dict) else None
        return sub if isinstance(sub, str) and sub else None

    @classmethod
    def from_json(cls, raw: str) -> "WorkloadOidcAuth":
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"WEIRKEY_WORKLOAD_OIDC_ISSUERS must be valid JSON: {exc}") from exc
        if not isinstance(data, list):
            raise ValueError("WEIRKEY_WORKLOAD_OIDC_ISSUERS must be a JSON array of objects")
        providers: list[WorkloadOidcProvider] = []
        for idx, item in enumerate(data):
            if not isinstance(item, dict):
                raise ValueError(f"WEIRKEY_WORKLOAD_OIDC_ISSUERS[{idx}] must be an object")
            unknown = set(item) - {"name", "issuer", "audience", "jwks_uri"}
            if unknown:
                raise ValueError(
                    f"WEIRKEY_WORKLOAD_OIDC_ISSUERS[{idx}] has unknown keys: "
                    f"{', '.join(sorted(unknown))}"
                )
            for field in ("name", "issuer", "audience"):
                if not isinstance(item.get(field), str) or not item[field]:
                    raise ValueError(
                        f"WEIRKEY_WORKLOAD_OIDC_ISSUERS[{idx}].{field} must be a non-empty string"
                    )
            jwks_uri = item.get("jwks_uri")
            if jwks_uri is not None and not isinstance(jwks_uri, str):
                raise ValueError(f"WEIRKEY_WORKLOAD_OIDC_ISSUERS[{idx}].jwks_uri must be a string")
            providers.append(
                WorkloadOidcProvider(
                    name=item["name"],
                    issuer=item["issuer"],
                    audience=item["audience"],
                    jwks_uri=jwks_uri,
                )
            )
        return cls(providers)

    def start(self) -> threading.Event:
        stop = threading.Event()
        for provider in self.providers:
            provider.start(stop)
        return stop

    def verify(self, token: str) -> tuple[str, str] | None:
        """Return `(provider_name, sub)` for a verified workload JWT, or None."""
        try:
            jwt.get_unverified_header(token)
            unverified = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
        except jwt.PyJWTError:
            return None
        iss = unverified.get("iss") if isinstance(unverified, dict) else None
        if not isinstance(iss, str):
            return None
        provider = self._by_issuer.get(iss)
        if provider is None:
            return None
        aud = unverified.get("aud")
        auds = [aud] if isinstance(aud, str) else aud if isinstance(aud, list) else []
        if provider.audience not in auds or (
            len(auds) > 1 and unverified.get("azp") != provider.audience
        ):
            return None
        sub = provider.subject(token)
        return (provider.name, sub) if sub is not None else None

    def actor_for(self, session: Session, provider_name: str, sub: str) -> Actor | None:
        """The enabled agent actor linked to a verified workload identity."""
        actor = session.scalars(
            select(Actor).where(Actor.external_id == workload_external_id(provider_name, sub))
        ).first()
        if actor is None or actor.kind is not ActorKind.AGENT or is_disabled(session, actor):
            return None
        return actor
