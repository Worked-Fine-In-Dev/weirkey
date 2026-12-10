from sqlalchemy import select
from sqlalchemy.orm import Session

from weirkey import evidence
from weirkey.auth import hash_token
from weirkey.config import Settings
from weirkey.models import Actor, ActorKind, ApiToken


def ensure_bootstrap_admin(session: Session, settings: Settings) -> None:
    """Create the first admin from WEIRKEY_BOOTSTRAP_ADMIN_TOKEN if it is not already known."""
    if settings.bootstrap_admin_token is None:
        return
    digest = hash_token(settings.bootstrap_admin_token.get_secret_value())
    if session.scalars(select(ApiToken).where(ApiToken.token_hash == digest)).first():
        return
    admin = Actor(kind=ActorKind.HUMAN, name=settings.bootstrap_admin_name, is_admin=True)
    session.add(admin)
    session.flush()
    session.add(ApiToken(actor_id=admin.id, token_hash=digest))
    evidence.record(session, "actor.bootstrapped", actor_id=admin.id, payload={"name": admin.name})
    session.commit()
