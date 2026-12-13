import pytest
from pydantic import SecretStr
from sqlalchemy.orm import Session

from weirkey_server.auth import actor_for_token, issue_token
from weirkey_server.bootstrap import ensure_bootstrap_admin
from weirkey_server.config import Settings
from weirkey_server.models import Actor, ActorKind

ONE = "wk_one_" + "1" * 32
TWO = "wk_two_" + "2" * 32


def test_rotating_bootstrap_token_revokes_old(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(
        session, settings.model_copy(update={"bootstrap_admin_token": SecretStr(ONE)})
    )
    first = actor_for_token(session, ONE)
    assert first is not None and first.is_admin

    ensure_bootstrap_admin(
        session, settings.model_copy(update={"bootstrap_admin_token": SecretStr(TWO)})
    )
    assert actor_for_token(session, ONE) is None
    second = actor_for_token(session, TWO)
    assert second is not None and second.id == first.id


def _with_token(settings: Settings, token: str, name: str = "admin") -> Settings:
    return settings.model_copy(
        update={"bootstrap_admin_token": SecretStr(token), "bootstrap_admin_name": name}
    )


def test_revoked_bootstrap_token_is_rejected(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(session, _with_token(settings, ONE))
    ensure_bootstrap_admin(session, _with_token(settings, TWO))
    ensure_bootstrap_admin(session, _with_token(settings, ONE))
    assert actor_for_token(session, ONE) is None, "a revoked token is never revived"
    assert actor_for_token(session, TWO) is not None


def test_rotation_ignores_other_admins_with_same_name(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(session, _with_token(settings, ONE, name="root"))
    other = Actor(kind=ActorKind.HUMAN, name="ops", is_admin=True)
    session.add(other)
    session.flush()
    other_token = issue_token(session, other, issued_by=other, expires_at=None)[0]
    session.commit()

    ensure_bootstrap_admin(session, _with_token(settings, TWO, name="ops"))
    assert actor_for_token(session, other_token) is not None
    rotated = actor_for_token(session, TWO)
    assert rotated is not None and rotated.id != other.id


def test_short_bootstrap_token_is_refused(settings: Settings) -> None:
    with pytest.raises(ValueError, match="at least 32"):
        Settings(database_url=settings.database_url, bootstrap_admin_token="wk_dev_admin")


def test_unsetting_bootstrap_token_revokes_it(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(session, _with_token(settings, ONE))
    admin = actor_for_token(session, ONE)
    assert admin is not None
    minted = issue_token(session, admin, issued_by=admin, expires_at=None)[0]
    session.commit()

    ensure_bootstrap_admin(session, settings.model_copy(update={"bootstrap_admin_token": None}))
    assert actor_for_token(session, ONE) is None
    assert actor_for_token(session, minted) is not None, "only the environment token is revoked"


def test_unsetting_revokes_relinked_bootstrap_token(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(session, _with_token(settings, ONE))
    admin = actor_for_token(session, ONE)
    assert admin is not None
    admin.external_id = "slack:U0123"
    session.commit()

    ensure_bootstrap_admin(session, settings.model_copy(update={"bootstrap_admin_token": None}))
    assert actor_for_token(session, ONE) is None
