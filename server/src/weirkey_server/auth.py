import hashlib
import hmac
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from weirkey_server.models import Actor, ApiToken

TOKEN_PREFIX = "wk_"  # noqa: S105 - prefix, not a secret


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(session: Session, actor: Actor) -> str:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    session.add(ApiToken(actor_id=actor.id, token_hash=hash_token(token)))
    return token


def actor_for_token(session: Session, token: str) -> Actor | None:
    digest = hash_token(token)
    row = session.scalars(
        select(ApiToken).where(ApiToken.token_hash == digest, ApiToken.revoked.is_(False))
    ).one_or_none()
    if row is None or not hmac.compare_digest(row.token_hash, digest):
        return None
    return row.actor
