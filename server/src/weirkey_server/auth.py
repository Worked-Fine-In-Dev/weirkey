import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from weirkey_server.config import Settings
from weirkey_server.errors import ConflictError, InvalidInputError
from weirkey_server.models import Actor, ActorControl, ActorKind, ApiToken, utcnow

TOKEN_PREFIX = "wk_"  # noqa: S105 - prefix, not a secret
# How stale last_used_at may get, so a busy token isn't written on every request.
LAST_USED_RESOLUTION = timedelta(minutes=5)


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


def token_expiry(settings: Settings, days: int | None) -> datetime:
    days = settings.default_token_ttl_days if days is None else days
    if days > settings.max_token_ttl_days:
        raise InvalidInputError(f"tokens can last at most {settings.max_token_ttl_days} days")
    return utcnow() + timedelta(days=days)


def lock_sign_in(session: Session, external_id: str | None) -> None:
    """Lock the actor a sign-in is linked to, refusing if it no longer is.

    A relink locks that actor too, so it either runs first or sees, and revokes, what's minted
    from the sign-in. Take it before other writes. NO KEY UPDATE leaves foreign-key checks
    on the actor unblocked.
    """
    if external_id is None:
        return
    linked = session.scalars(
        select(Actor)
        .where(Actor.external_id == external_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if linked is None:
        raise ConflictError("the sign-in this token would come from is no longer linked")


def issue_token(
    session: Session,
    actor: Actor,
    issued_by: Actor,
    *,
    expires_at: datetime | None,
    via_external_id: str | None = None,
) -> tuple[str, ApiToken]:
    lock_sign_in(session, via_external_id)
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    row = ApiToken(
        actor_id=actor.id,
        token_hash=hash_token(token),
        issued_by_id=issued_by.id,
        expires_at=expires_at,
        issued_via_external_id=via_external_id,
    )
    session.add(row)
    record_control(session, actor, issued_by, "token")
    return token, row


def revoke_tokens(session: Session, actor: Actor) -> int:
    result = session.execute(
        update(ApiToken)
        .where(ApiToken.actor_id == actor.id, ApiToken.revoked.is_(False))
        .values(revoked=True)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def enroll_token(
    session: Session, actor: Actor, by: Actor, token_hash: str, *, expires_at: datetime
) -> ApiToken:
    """Register a token ``actor`` made themselves, by its hash, so ``by`` never sees it.

    It counts as the actor's own (issued by the actor), like a token rotated with no issuer.
    """
    row = ApiToken(
        actor_id=actor.id,
        token_hash=token_hash,
        issued_by_id=actor.id,
        expires_at=expires_at,
        enrolled_by_id=by.id,
    )
    session.add(row)
    return row


def revoke_sign_in_tokens(session: Session, external_id: str) -> int:
    """Revoke the tokens minted through a sign-in, or with tokens that were.

    Whoever held that sign-in saw them, so they go when the sign-in is relinked or unlinked.
    """
    result = session.execute(
        update(ApiToken)
        .where(ApiToken.issued_via_external_id == external_id, ApiToken.revoked.is_(False))
        .values(revoked=True)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def token_for(session: Session, token: str) -> ApiToken | None:
    """The live token row, or None if the token is unknown, revoked, expired, or its actor disabled.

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
    now = utcnow()
    if row.expires_at is not None and row.expires_at <= now:
        return None
    stale = now - LAST_USED_RESOLUTION
    if row.last_used_at is None or row.last_used_at <= stale:
        # Re-checked in the UPDATE, so concurrent requests write once per window.
        session.execute(
            update(ApiToken)
            .where(
                ApiToken.id == row.id,
                or_(ApiToken.last_used_at.is_(None), ApiToken.last_used_at <= stale),
            )
            .values(last_used_at=now)
            .execution_options(synchronize_session=False)
        )
        session.commit()
        session.refresh(row)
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
