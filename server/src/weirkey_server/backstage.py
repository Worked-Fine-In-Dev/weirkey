"""Sign-in with Backstage: a Backstage user acts as the actor linked to their entity ref.

Backstage's proxy forwards the signed-in user's Backstage token (`credentials: forward`).
Weirkey checks its signature against the Backstage auth backend's published keys and acts as
the human actor whose `external_id` is `backstage:<user entity ref>`, as for Slack.

Backstage gives that same token to every proxy endpoint that forwards credentials and to its
backend plugins, so the token alone doesn't show the user meant to call Weirkey. Weirkey accepts
it only with the secret that Weirkey's own proxy endpoint adds in the `X-Weirkey-Proxy` header.
"""

import hmac
import logging

import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from weirkey_server.models import Actor, ActorKind

log = logging.getLogger(__name__)

USER_TOKEN_TYPE = "vnd.backstage.user"  # noqa: S105
AUDIENCE = "backstage"
PROXY_HEADER = "X-Weirkey-Proxy"
ALGORITHMS = frozenset(
    {"ES256", "ES384", "ES512", "RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "EdDSA"}
)


def external_id(user_ref: str) -> str:
    """The `external_id` an actor needs so Weirkey knows which Backstage user it is."""
    return f"backstage:{user_ref}"


class BackstageAuth:
    def __init__(
        self, auth_url: str, proxy_secret: str, jwks: jwt.PyJWKClient | None = None
    ) -> None:
        if not proxy_secret:
            raise ValueError("a Backstage proxy secret is required")
        self._proxy_secret = proxy_secret.encode()
        # Backstage issues user tokens with its auth backend's base URL as the issuer.
        self.issuer = auth_url.rstrip("/")
        self._jwks = jwks or jwt.PyJWKClient(
            f"{self.issuer}/.well-known/jwks.json", lifespan=300, timeout=10
        )

    def from_proxy(self, header: str | None) -> bool:
        """Whether a request came through Weirkey's Backstage proxy endpoint."""
        return header is not None and hmac.compare_digest(header.encode(), self._proxy_secret)

    def user_ref(self, token: str) -> str | None:
        """The verified user entity ref (`user:default/jane`), or None for any other token."""
        try:
            if jwt.get_unverified_header(token).get("typ") != USER_TOKEN_TYPE:
                return None
            key = self._jwks.get_signing_key_from_jwt(token)
            if key.algorithm_name not in ALGORITHMS:
                return None
            claims = jwt.decode(
                token,
                key.key,
                algorithms=[key.algorithm_name],
                audience=AUDIENCE,
                issuer=self.issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWKClientConnectionError:
            log.warning("could not fetch Backstage signing keys from %s", self.issuer)
            return None
        except jwt.PyJWTError:
            return None
        sub = claims["sub"]
        return sub if isinstance(sub, str) and sub.startswith("user:") else None

    def actor_for(self, session: Session, ref: str) -> Actor | None:
        """The enabled human actor linked to a verified Backstage user ref."""
        actor = session.scalars(select(Actor).where(Actor.external_id == external_id(ref))).first()
        if actor is None or actor.kind is not ActorKind.HUMAN or actor.disabled:
            return None
        return actor
