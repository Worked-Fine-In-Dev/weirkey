from sqlalchemy import select, update
from sqlalchemy.orm import Session

from weirkey import evidence
from weirkey.auth import hash_token
from weirkey.config import Settings
from weirkey.models import Actor, ActorKind, ApiToken

BOOTSTRAP_EXTERNAL_ID = "weirkey:bootstrap-admin"


def ensure_bootstrap_admin(session: Session, settings: Settings) -> None:
    """Create the bootstrap admin from WEIRKEY_BOOTSTRAP_ADMIN_TOKEN.

    Changing the token rotates it: the bootstrap admin's other tokens are revoked.
    """
    if settings.bootstrap_admin_token is None:
        return
    digest = hash_token(settings.bootstrap_admin_token.get_secret_value())
    existing = session.scalars(select(ApiToken).where(ApiToken.token_hash == digest)).first()
    if existing is not None and not existing.revoked:
        return
    admin = session.scalars(select(Actor).where(Actor.external_id == BOOTSTRAP_EXTERNAL_ID)).first()
    if existing is not None and (admin is None or existing.actor_id != admin.id):
        raise RuntimeError("the bootstrap admin token was issued to a different actor")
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
    if existing is None:
        session.add(ApiToken(actor_id=admin.id, token_hash=digest))
    else:
        existing.revoked = False
    evidence.record(session, event, actor_id=admin.id, payload={"name": admin.name})
    session.commit()
