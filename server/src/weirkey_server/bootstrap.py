import logging

from sqlalchemy import false, or_, select, update
from sqlalchemy.orm import Session

from weirkey_server import evidence
from weirkey_server.auth import hash_token, revoke_sign_in_tokens
from weirkey_server.config import Settings
from weirkey_server.models import Actor, ActorKind, ApiToken

BOOTSTRAP_EXTERNAL_ID = "weirkey:bootstrap-admin"

logger = logging.getLogger(__name__)


def ensure_bootstrap_admin(session: Session, settings: Settings) -> None:
    """Create the bootstrap admin from WEIRKEY_BOOTSTRAP_ADMIN_TOKEN.

    Changing the token rotates it: the bootstrap admin's other tokens are revoked.
    Unsetting it retires the bootstrap admin: every token it holds is revoked and any sign-in
    linked to it is unlinked.
    """
    if settings.bootstrap_admin_token is None:
        _revoke_bootstrap_token(session)
        return
    digest = hash_token(settings.bootstrap_admin_token.get_secret_value())
    existing = session.scalars(select(ApiToken).where(ApiToken.token_hash == digest)).first()
    if existing is not None:
        if existing.revoked:
            logger.warning("WEIRKEY_BOOTSTRAP_ADMIN_TOKEN was revoked; it stays revoked")
        return
    admin = bootstrap_admin(session)
    if admin is None:
        admin = Actor(
            kind=ActorKind.HUMAN,
            name=settings.bootstrap_admin_name,
            external_id=BOOTSTRAP_EXTERNAL_ID,
            is_admin=True,
        )
        session.add(admin)
        session.flush()
        event = "actor.bootstrapped"
    else:
        session.execute(update(ApiToken).where(ApiToken.actor_id == admin.id).values(revoked=True))
        event = "token.rotated"
    session.add(ApiToken(actor_id=admin.id, token_hash=digest))
    evidence.record(session, event, actor_id=admin.id, payload={"name": admin.name})
    session.commit()


def bootstrap_admin(session: Session) -> Actor | None:
    """The actor holding environment tokens (the only tokens with no issuer), even if relinked."""
    by_token = session.scalars(
        select(Actor)
        .join(ApiToken, ApiToken.actor_id == Actor.id)
        .where(ApiToken.issued_by_id.is_(None))
    ).first()
    if by_token is not None:
        return by_token
    return session.scalars(select(Actor).where(Actor.external_id == BOOTSTRAP_EXTERNAL_ID)).first()


def is_bootstrap_admin(session: Session, actor: Actor) -> bool:
    admin = bootstrap_admin(session)
    return admin is not None and admin.id == actor.id


def _revoke_bootstrap_token(session: Session) -> None:
    admin = bootstrap_admin(session)
    held_by_admin = ApiToken.actor_id == admin.id if admin is not None else false()
    live = session.scalars(
        select(ApiToken).where(
            or_(ApiToken.issued_by_id.is_(None), held_by_admin), ApiToken.revoked.is_(False)
        )
    ).all()
    for token in live:
        token.revoked = True
        evidence.record(
            session,
            "token.revoked",
            actor_id=token.actor_id,
            payload={"reason": "bootstrap token unset"},
        )
    if admin is not None and admin.external_id not in (None, BOOTSTRAP_EXTERNAL_ID):
        unlinked = admin.external_id
        admin.external_id = None
        evidence.record(
            session,
            "actor.updated",
            actor_id=admin.id,
            payload={
                "actor": admin.id,
                "changes": {"external_id": None},
                "reason": "bootstrap token unset",
                "sign_in_tokens_revoked": revoke_sign_in_tokens(session, unlinked),
            },
        )
    session.commit()
