import logging

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from weirkey_server import evidence
from weirkey_server.auth import hash_token
from weirkey_server.config import Settings
from weirkey_server.models import Actor, ActorKind, ApiToken

BOOTSTRAP_EXTERNAL_ID = "weirkey:bootstrap-admin"

logger = logging.getLogger(__name__)


def ensure_bootstrap_admin(session: Session, settings: Settings) -> None:
    """Create the bootstrap admin from WEIRKEY_BOOTSTRAP_ADMIN_TOKEN.

    Changing the token rotates it: the bootstrap admin's other tokens are revoked.
    Unsetting it revokes the bootstrap token.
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
    admin = _bootstrap_admin(session)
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


def _bootstrap_admin(session: Session) -> Actor | None:
    """The actor holding environment tokens (the only tokens with no issuer), even if relinked."""
    by_token = session.scalars(
        select(Actor)
        .join(ApiToken, ApiToken.actor_id == Actor.id)
        .where(ApiToken.issued_by_id.is_(None))
    ).first()
    if by_token is not None:
        return by_token
    return session.scalars(select(Actor).where(Actor.external_id == BOOTSTRAP_EXTERNAL_ID)).first()


def _revoke_bootstrap_token(session: Session) -> None:
    live = session.scalars(
        select(ApiToken).where(ApiToken.issued_by_id.is_(None), ApiToken.revoked.is_(False))
    ).all()
    for token in live:
        token.revoked = True
        evidence.record(
            session,
            "token.revoked",
            actor_id=token.actor_id,
            payload={"reason": "bootstrap token unset"},
        )
    session.commit()
