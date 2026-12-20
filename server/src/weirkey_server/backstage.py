"""Sign-in with Backstage: a Backstage user acts as the actor linked to their entity ref.

Weirkey's Backstage backend plugin (`backstage-plugin-weirkey-backend`) checks the user's
Backstage sign-in, then calls Weirkey with a short-lived assertion it signs with its own
Ed25519 key. Weirkey verifies it against the plugin's public key and acts as the human actor
whose `external_id` is `backstage:<user entity ref>`, as for Slack.

Weirkey never accepts the user's own Backstage token: Backstage gives that same token to every
proxy endpoint that forwards credentials and to its backend plugins, so whoever received it
could replay it. An assertion names Weirkey as its audience and the one method and path it was
signed for, and expires within minutes.
"""

import logging

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from sqlalchemy import select
from sqlalchemy.orm import Session

from weirkey_server.models import Actor, ActorKind

log = logging.getLogger(__name__)

TOKEN_TYPE = "vnd.weirkey.backstage"  # noqa: S105
ISSUER = "backstage-plugin-weirkey-backend"
AUDIENCE = "weirkey"
# The plugin signs each assertion for 60 seconds; longer-lived ones are refused.
MAX_LIFETIME_SECONDS = 300
CLOCK_SKEW_SECONDS = 30


def external_id(user_ref: str) -> str:
    """The `external_id` an actor needs so Weirkey knows which Backstage user it is."""
    return f"backstage:{user_ref}"


def load_public_key(pem: str) -> Ed25519PublicKey:
    """The backend plugin's Ed25519 public key, from PEM (`openssl pkey -pubout`)."""
    try:
        key = load_pem_public_key(pem.strip().encode())
    except ValueError:
        raise ValueError("WEIRKEY_BACKSTAGE_PUBLIC_KEY is not a PEM public key") from None
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("WEIRKEY_BACKSTAGE_PUBLIC_KEY must be an Ed25519 public key")
    return key


class BackstageAuth:
    def __init__(self, public_key: Ed25519PublicKey | str) -> None:
        self._key = load_public_key(public_key) if isinstance(public_key, str) else public_key

    def user_ref(self, token: str, method: str, path: str) -> str | None:
        """The user entity ref (`user:default/jane`) a valid assertion for this call names."""
        try:
            if jwt.get_unverified_header(token).get("typ") != TOKEN_TYPE:
                return None
            claims = jwt.decode(
                token,
                self._key,
                algorithms=["EdDSA"],
                audience=AUDIENCE,
                issuer=ISSUER,
                leeway=CLOCK_SKEW_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "htm", "htu"]},
            )
        except jwt.PyJWTError:
            return None
        lifetime = claims["exp"] - claims["iat"]
        if not isinstance(lifetime, int) or not 0 < lifetime <= MAX_LIFETIME_SECONDS:
            return None
        if claims["htm"] != method or claims["htu"] != path:
            return None
        sub = claims["sub"]
        return sub if isinstance(sub, str) and sub.startswith("user:") else None

    def actor_for(self, session: Session, ref: str) -> Actor | None:
        """The enabled human actor linked to a verified Backstage user ref."""
        actor = session.scalars(select(Actor).where(Actor.external_id == external_id(ref))).first()
        if actor is None or actor.kind is not ActorKind.HUMAN or actor.disabled:
            return None
        return actor
