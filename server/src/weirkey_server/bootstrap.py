import logging

from sqlalchemy import false, or_, select, update
from sqlalchemy.orm import Session

from weirkey_server import evidence
from weirkey_server.auth import hash_token, revoke_sign_in_tokens
from weirkey_server.config import Settings
from weirkey_server.models import Actor, ActorKind, ApiToken, utcnow

BOOTSTRAP_EXTERNAL_ID = "weirkey:bootstrap-admin"

logger = logging.getLogger(__name__)


def ensure_bootstrap_admin(
    session: Session, settings: Settings, *, oidc: bool | None = None
) -> None:
    """Create the bootstrap admin from WEIRKEY_BOOTSTRAP_ADMIN_TOKEN.

    Changing the token rotates it: the bootstrap admin's other tokens are revoked.
    Unsetting it retires the bootstrap admin: every token it holds or minted, directly or with a
    token it minted, is revoked and any sign-in linked to it is unlinked. Admins then sign in
    with OIDC, so ``oidc`` (default: whether settings configure it) says whether they can, or
    with enrolled tokens if settings allow them. While they don't, enrolled tokens are revoked.
    """
    if not settings.allow_enrolled_tokens:
        _revoke_enrolled_tokens(session)
    if settings.bootstrap_admin_token is None:
        if oidc is None:
            oidc = bool(settings.oidc_issuer and settings.oidc_client_id)
        why = _why_no_admin_can_sign_in(session, oidc, settings.allow_enrolled_tokens)
        retiring = bootstrap_admin(session) is not None
        _revoke_bootstrap_token(session)
        if retiring and why is not None:
            logger.warning(
                "WEIRKEY_BOOTSTRAP_ADMIN_TOKEN is unset and %s, so no admin can sign in: every "
                "token the bootstrap admin minted, directly or through the admins it created, "
                "is revoked. To recover, set WEIRKEY_BOOTSTRAP_ADMIN_TOKEN again (a new value) "
                "and restart, configure OIDC and link each first admin's sign-in, then unset it "
                "and restart (or, without OIDC, enroll their own tokens: see docs/security.md)",
                why,
            )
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


def _minted_with_bootstrap_token(session: Session, admin: Actor) -> list[ApiToken]:
    """Tokens minted with the bootstrap token, or with a token that was, through no sign-in.

    Whoever held the bootstrap token saw every token it minted, and could mint more with those;
    a token minted through a sign-in (its issued_via_external_id) came from that sign-in instead.
    Revoked tokens count too: they could mint while they were live.
    """
    return _minted_by(session, {admin.id})


def _minted_by(session: Session, holders: set[str]) -> list[ApiToken]:
    """Tokens ``holders`` minted through no sign-in, and those minted with them, recursively.

    An enrolled token was minted by no one (its holder made it), so it isn't one of them.
    """
    return _mint_chain(session, holders)[1]


def _mint_chain(session: Session, holders: set[str]) -> tuple[set[str], list[ApiToken]]:
    """``holders`` and everyone they minted a token for (see ``_minted_by``), and those tokens."""
    holders = set(holders)
    frontier = set(holders)
    found: dict[str, ApiToken] = {}
    while frontier:
        minted = session.scalars(
            select(ApiToken).where(
                ApiToken.issued_by_id.in_(frontier),
                ApiToken.issued_via_external_id.is_(None),
                ApiToken.enrolled_by_id.is_(None),
            )
        ).all()
        frontier = set()
        for token in minted:
            found[token.id] = token
            if token.actor_id not in holders:
                holders.add(token.actor_id)
                frontier.add(token.actor_id)
    return holders, list(found.values())


def minted_with_bootstrap_token(session: Session, token: ApiToken | None) -> bool:
    """Whether ``token`` is the bootstrap admin's, or was minted with a token that was, through
    no sign-in: whoever holds the bootstrap token could have used it. An enrolled token isn't:
    only its holder ever had it."""
    if token is None or token.issued_via_external_id is not None or token.enrolled_by_id:
        return False
    admin = bootstrap_admin(session)
    if admin is None:
        return False
    if token.actor_id == admin.id or token.issued_by_id is None:
        return True
    return token.issued_by_id in _mint_chain(session, {admin.id})[0]


def bootstrap_chain_is_live(session: Session, admin: Actor) -> bool:
    """Whether the bootstrap admin, or anyone it minted a token for through no sign-in, holds
    such a token that still works: whoever holds the bootstrap token could use it."""
    now = utcnow()
    held = session.scalars(
        select(ApiToken).where(ApiToken.actor_id == admin.id, ApiToken.revoked.is_(False))
    ).all()
    tokens = [*held, *_minted_with_bootstrap_token(session, admin)]
    return any(not t.revoked and (t.expires_at is None or t.expires_at > now) for t in tokens)


def _revoke(session: Session, tokens: list[ApiToken], reason: str) -> None:
    live = [t for t in tokens if not t.revoked]
    for token in live:
        token.revoked = True
    # Lock the token rows before the evidence head, in the order rotating a token takes them.
    session.flush()
    for token in live:
        evidence.record(
            session, "token.revoked", actor_id=token.actor_id, payload={"reason": reason}
        )


def _revoke_enrolled_tokens(session: Session) -> None:
    """Revoke enrolled tokens and every token minted with one, directly or not, through no sign-in.

    Whoever enrolled them chose who each admin is, so tokens those admins minted go too.
    """
    holders = set(
        session.scalars(select(ApiToken.actor_id).where(ApiToken.enrolled_by_id.is_not(None)))
    )
    if not holders:
        return
    enrolled = session.scalars(select(ApiToken).where(ApiToken.enrolled_by_id.is_not(None))).all()
    found = {t.id: t for t in [*enrolled, *_minted_by(session, holders)]}
    if any(not t.revoked for t in found.values()):
        logger.warning(
            "WEIRKEY_ALLOW_ENROLLED_TOKENS is off: revoking every enrolled token and every token "
            "minted with one; admins sign in with OIDC"
        )
    _revoke(session, list(found.values()), "enrolled tokens off")
    session.commit()


def _revoke_bootstrap_token(session: Session) -> None:
    admin = bootstrap_admin(session)
    held_by_admin = ApiToken.actor_id == admin.id if admin is not None else false()
    live = {
        t.id: t
        for t in session.scalars(
            select(ApiToken).where(
                or_(ApiToken.issued_by_id.is_(None), held_by_admin), ApiToken.revoked.is_(False)
            )
        )
    }
    if admin is not None:
        live |= {t.id: t for t in _minted_with_bootstrap_token(session, admin) if not t.revoked}
    _revoke(session, list(live.values()), "bootstrap token unset")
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


def _why_no_admin_can_sign_in(session: Session, oidc: bool, enrolled: bool = False) -> str | None:
    """Why no admin but the bootstrap admin can sign in with OIDC or an enrolled token, or None
    if one can."""
    root = bootstrap_admin(session)
    admins = select(Actor.id).where(
        Actor.is_admin.is_(True),
        Actor.disabled.is_(False),
        Actor.kind == ActorKind.HUMAN,
        Actor.id != (root.id if root is not None else ""),
    )
    if enrolled:
        now = utcnow()
        holds_enrolled = admins.join(ApiToken, ApiToken.actor_id == Actor.id).where(
            ApiToken.enrolled_by_id.is_not(None),
            ApiToken.revoked.is_(False),
            or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now),
        )
        if session.scalars(holds_enrolled).first() is not None:
            return None
    if not oidc:
        return "OIDC sign-in is not configured (WEIRKEY_OIDC_ISSUER, WEIRKEY_OIDC_CLIENT_ID)" + (
            " and no enabled admin holds a live enrolled token" if enrolled else ""
        )
    linked = session.scalars(admins.where(Actor.external_id.startswith("oidc:"))).first()
    return None if linked is not None else "no enabled admin is linked to an OIDC sign-in"
