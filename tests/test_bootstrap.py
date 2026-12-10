from pydantic import SecretStr
from sqlalchemy.orm import Session

from weirkey.auth import actor_for_token
from weirkey.bootstrap import ensure_bootstrap_admin
from weirkey.config import Settings


def test_rotating_bootstrap_token_revokes_old(session: Session, settings: Settings) -> None:
    ensure_bootstrap_admin(
        session, settings.model_copy(update={"bootstrap_admin_token": SecretStr("wk_one")})
    )
    first = actor_for_token(session, "wk_one")
    assert first is not None and first.is_admin

    ensure_bootstrap_admin(
        session, settings.model_copy(update={"bootstrap_admin_token": SecretStr("wk_two")})
    )
    assert actor_for_token(session, "wk_one") is None
    second = actor_for_token(session, "wk_two")
    assert second is not None and second.id == first.id
