import hashlib
import hmac
import secrets

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from weirkey_server.models import Actor, ActorControl, ActorKind, ApiToken

TOKEN_PREFIX = "wk_"  # noqa: S105 - prefix, not a secret


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def record_control(
    session: Session, actor: Actor, by: Actor, via: str, external_id: str | None = None
) -> None:
    """Note that ``by`` can now act as ``actor``; kept even once that control is gone."""
    if by.id != actor.id:
        session.add(
            ActorControl(actor_id=actor.id, controller_id=by.id, via=via, external_id=external_id)
        )


def issue_token(session: Session, actor: Actor, issued_by: Actor) -> str:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    session.add(
        ApiToken(actor_id=actor.id, token_hash=hash_token(token), issued_by_id=issued_by.id)
    )
    record_control(session, actor, issued_by, "token")
    return token


def revoke_tokens(session: Session, actor: Actor) -> int:
    result = session.execute(
        update(ApiToken)
        .where(ApiToken.actor_id == actor.id, ApiToken.revoked.is_(False))
        .values(revoked=True)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def token_for(session: Session, token: str) -> ApiToken | None:
    """The live token row, or None if the token is unknown, revoked, or its actor disabled.

    An agent's token also stops working while its owner is disabled.
    """
    digest = hash_token(token)
    row = session.scalars(
        select(ApiToken).where(ApiToken.token_hash == digest, ApiToken.revoked.is_(False))
    ).one_or_none()
    if (
        row is None
        or not hmac.compare_digest(row.token_hash, digest)
        or is_disabled(session, row.actor)
    ):
        return None
    return row


def is_disabled(session: Session, actor: Actor) -> bool:
    """Whether the actor, or the human who owns it if it is an agent, is disabled."""
    if actor.disabled:
        return True
    if actor.kind is not ActorKind.AGENT or actor.owner_id is None:
        return False
    owner = session.get(Actor, actor.owner_id)
    return owner is not None and owner.disabled


def actor_for_token(session: Session, token: str) -> Actor | None:
    row = token_for(session, token)
    return row.actor if row else None
