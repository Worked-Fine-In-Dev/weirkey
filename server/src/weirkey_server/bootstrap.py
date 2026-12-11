from sqlalchemy import select, update
from sqlalchemy.orm import Session

from weirkey_server import evidence
from weirkey_server.auth import hash_token
from weirkey_server.config import Settings
from weirkey_server.models import Actor, ActorKind, ApiToken

BOOTSTRAP_EXTERNAL_ID = "weirkey:bootstrap-admin"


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
            raise RuntimeError("WEIRKEY_BOOTSTRAP_ADMIN_TOKEN was revoked; set a new token")
        return
    admin = session.scalars(select(Actor).where(Actor.external_id == BOOTSTRAP_EXTERNAL_ID)).first()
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


def _revoke_bootstrap_token(session: Session) -> None:
    admin = session.scalars(select(Actor).where(Actor.external_id == BOOTSTRAP_EXTERNAL_ID)).first()
    if admin is None:
        return
    result = session.execute(
        update(ApiToken)
        .where(
            ApiToken.actor_id == admin.id,
            ApiToken.issued_by_id.is_(None),
            ApiToken.revoked.is_(False),
        )
        .values(revoked=True)
    )
    if getattr(result, "rowcount", 0):
        evidence.record(
            session, "token.revoked", actor_id=admin.id, payload={"reason": "bootstrap token unset"}
        )
    session.commit()
