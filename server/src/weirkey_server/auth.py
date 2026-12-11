import hashlib
import hmac
import secrets

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from weirkey_server.models import Actor, ApiToken

TOKEN_PREFIX = "wk_"  # noqa: S105 - prefix, not a secret


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(session: Session, actor: Actor, issued_by: Actor) -> str:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    session.add(
        ApiToken(actor_id=actor.id, token_hash=hash_token(token), issued_by_id=issued_by.id)
    )
    return token


def revoke_tokens(session: Session, actor: Actor) -> int:
    result = session.execute(
        update(ApiToken)
        .where(ApiToken.actor_id == actor.id, ApiToken.revoked.is_(False))
        .values(revoked=True)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def token_for(session: Session, token: str) -> ApiToken | None:
    """The live token row, or None if the token is unknown, revoked, or its actor disabled."""
    digest = hash_token(token)
    row = session.scalars(
        select(ApiToken).where(ApiToken.token_hash == digest, ApiToken.revoked.is_(False))
    ).one_or_none()
    if row is None or not hmac.compare_digest(row.token_hash, digest) or row.actor.disabled:
        return None
    return row


def actor_for_token(session: Session, token: str) -> Actor | None:
    row = token_for(session, token)
    return row.actor if row else None
