from sqlalchemy import select, update
from sqlalchemy.orm import Session

from weirkey import evidence
from weirkey.auth import hash_token
from weirkey.config import Settings
from weirkey.models import Actor, ActorKind, ApiToken


def ensure_bootstrap_admin(session: Session, settings: Settings) -> None:
    """Create the bootstrap admin from WEIRKEY_BOOTSTRAP_ADMIN_TOKEN.

    Changing the token rotates it: the bootstrap admin's previous tokens are revoked.
    """
    if settings.bootstrap_admin_token is None:
        return
    digest = hash_token(settings.bootstrap_admin_token.get_secret_value())
    if session.scalars(select(ApiToken).where(ApiToken.token_hash == digest)).first():
        return
    admin = session.scalars(
        select(Actor)
        .where(Actor.name == settings.bootstrap_admin_name, Actor.is_admin.is_(True))
        .order_by(Actor.created_at)
    ).first()
    if admin is None:
        admin = Actor(kind=ActorKind.HUMAN, name=settings.bootstrap_admin_name, is_admin=True)
        session.add(admin)
        session.flush()
        event = "actor.bootstrapped"
    else:
        session.execute(update(ApiToken).where(ApiToken.actor_id == admin.id).values(revoked=True))
        event = "token.rotated"
    session.add(ApiToken(actor_id=admin.id, token_hash=digest))
    evidence.record(session, event, actor_id=admin.id, payload={"name": admin.name})
    session.commit()
