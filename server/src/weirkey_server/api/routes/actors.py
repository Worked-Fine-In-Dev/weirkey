from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from weirkey_server import evidence
from weirkey_server.api.deps import (
    ActorDep,
    AdminCallerDep,
    AdminDep,
    Caller,
    SessionDep,
    SettingsDep,
    TokenDep,
)
from weirkey_server.auth import (
    enroll_token,
    is_disabled,
    issue_token,
    record_control,
    revoke_sign_in_tokens,
    revoke_tokens,
    token_expiry,
)
from weirkey_server.bootstrap import is_bootstrap_admin, minted_with_bootstrap_token
from weirkey_server.config import Settings
from weirkey_server.errors import ConflictError, InvalidInputError, NotFoundError
from weirkey_server.lifecycle import ANY_ADMIN, credential_controller
from weirkey_server.models import Actor, ActorKind, ApiToken
from weirkey_server.schemas import (
    ActorCreate,
    ActorOut,
    ActorUpdate,
    ActorWithToken,
    RevokedOut,
    TokenCreate,
    TokenInfo,
    TokenOut,
)

router = APIRouter(prefix="/v1/actors", tags=["actors"])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=ActorWithToken)
def create_actor(
    body: ActorCreate, caller: AdminCallerDep, session: SessionDep, settings: SettingsDep
) -> ActorWithToken:
    admin = caller.actor
    _lock_actors(session, body.owner_id, sign_in=caller.sign_in)
    expires_at = token_expiry(settings, body.token_expires_in_days)
    _check_external_id_free(session, body.external_id)
    if body.external_id:
        _refuse_linking_with_bootstrap_chain(session, caller)
    _check_owner(session, body.owner_id, body.kind)
    if body.token_sha256 is not None:
        _check_enrollable(session, settings, body)
    actor = Actor(
        **body.model_dump(exclude={"token_expires_in_days", "token_sha256"}),
        created_by_id=admin.id,
        external_id_set_by_id=admin.id if body.external_id else None,
    )
    session.add(actor)
    session.flush()
    record_control(session, actor, admin, "created")
    if actor.external_id:
        record_control(session, actor, admin, "external_id", actor.external_id)
    token: str | None = None
    if body.token_sha256 is not None:
        row = enroll_token(session, actor, admin, body.token_sha256, expires_at=expires_at)
    else:
        token, row = issue_token(
            session, actor, issued_by=admin, expires_at=expires_at, via_external_id=caller.sign_in
        )
    evidence.record(
        session,
        "actor.created",
        actor_id=admin.id,
        payload={
            "actor": ActorOut.model_validate(actor).model_dump(mode="json"),
            "token_enrolled": token is None,
        },
    )
    session.commit()
    return ActorWithToken(
        **ActorOut.model_validate(actor).model_dump(), token=token, token_expires_at=row.expires_at
    )


@router.get("", response_model=list[ActorOut])
def list_actors(_: AdminDep, session: SessionDep) -> list[Actor]:
    return list(session.query(Actor).order_by(Actor.created_at))


@router.get("/me", response_model=ActorOut)
def me(actor: ActorDep) -> Actor:
    return actor


@router.get("/me/tokens", response_model=list[TokenInfo])
def my_tokens(actor: ActorDep, session: SessionDep) -> list[ApiToken]:
    return _tokens(session, actor)


@router.post("/me/tokens", status_code=status.HTTP_201_CREATED, response_model=TokenOut)
def rotate_my_token(
    actor: ActorDep,
    current: TokenDep,
    session: SessionDep,
    settings: SettingsDep,
    body: TokenCreate | None = None,
) -> TokenOut:
    """Replace every token you hold with a new one.

    The new token keeps the issuer and sign-in of the one used to rotate: whoever minted your
    token could have rotated it too, so rotating never makes it count as independently yours.
    An enrolled token stays enrolled, so turning enrolled tokens off still revokes it.
    """
    expires_at = token_expiry(settings, body.expires_in_days if body else None)
    _refuse_bootstrap_admin(session, actor)
    initial_owner_id = actor.owner_id if actor.kind is ActorKind.AGENT else None
    _lock_actors(
        session,
        actor.id,
        initial_owner_id,
        sign_in=current.issued_via_external_id,
    )
    actor = _get(session, actor.id, for_update=True)
    session.refresh(current)
    if current.revoked or is_disabled(session, actor):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "missing or invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if actor.kind is ActorKind.AGENT and actor.owner_id != initial_owner_id:
        raise ConflictError("actor ownership changed during token rotation; retry")
    issuer = session.get(Actor, current.issued_by_id) if current.issued_by_id else None
    revoke_tokens(session, actor)
    token, row = issue_token(
        session,
        actor,
        issued_by=issuer or actor,
        expires_at=expires_at,
        via_external_id=current.issued_via_external_id,
    )
    row.enrolled_by_id = current.enrolled_by_id
    evidence.record(
        session,
        "token.rotated",
        actor_id=actor.id,
        payload={"for_actor": actor.id, "expires_at": expires_at.isoformat()},
    )
    session.commit()
    return TokenOut(token=token, expires_at=row.expires_at)


@router.patch("/{actor_id}", response_model=ActorOut)
def update_actor(
    actor_id: str, body: ActorUpdate, caller: AdminCallerDep, session: SessionDep
) -> Actor:
    admin = caller.actor
    # Locked in primary-key order so concurrent relinks, owner transfers, creations, and token
    # rotations serialize without deadlocking on PostgreSQL.
    _lock_actors(
        session,
        actor_id,
        body.owner_id if "owner_id" in body.model_fields_set else None,
    )
    actor = _get(session, actor_id, for_update=True)
    previous_sign_in = actor.external_id
    previous_owner_id = actor.owner_id
    changes = body.model_dump(exclude_unset=True)
    linking = bool(changes.get("external_id"))
    if linking and is_bootstrap_admin(session, actor):
        raise InvalidInputError(
            "the bootstrap admin can't have a sign-in; link it to an admin you created"
        )
    if linking:
        _refuse_linking_with_bootstrap_chain(session, caller)
    if changes.get("disabled"):
        _refuse_bootstrap_admin(session, actor)
    linker = _own_credential_setter(session, caller) if linking and actor.id == admin.id else admin
    if "external_id" in changes and changes["external_id"] != actor.external_id:
        _check_external_id_free(session, changes["external_id"])
        actor.external_id_set_by_id = linker.id if changes["external_id"] else None
    elif linking and actor.external_id_set_by_id is None:
        actor.external_id_set_by_id = linker.id  # re-linked: it was linked before we recorded who
    if linking:
        record_control(session, actor, linker, "external_id", changes["external_id"])
    if "owner_id" in changes:
        if actor.kind is not ActorKind.AGENT:
            raise InvalidInputError("only agents may change owner_id")
        _check_owner(session, changes["owner_id"], actor.kind)
    if changes.get("is_approver") and actor.kind is not ActorKind.HUMAN:
        raise InvalidInputError("agents cannot be approvers")
    if changes.get("disabled") and actor.id == admin.id:
        raise InvalidInputError("you cannot disable yourself")
    for field, value in changes.items():
        setattr(actor, field, value)
    payload: dict[str, object] = {"actor": actor.id, "changes": changes}
    if previous_sign_in is not None and actor.external_id != previous_sign_in:
        payload["sign_in_tokens_revoked"] = revoke_sign_in_tokens(session, previous_sign_in)
    if (
        actor.kind is ActorKind.AGENT
        and previous_owner_id is not None
        and actor.owner_id != previous_owner_id
    ):
        payload["owner_tokens_revoked"] = revoke_tokens(session, actor)
    if actor.disabled:
        revoke_tokens(session, actor)
        # Its agents act on its behalf, so they lose their tokens with it.
        agents = session.scalars(
            select(Actor).where(Actor.owner_id == actor.id, Actor.kind == ActorKind.AGENT)
        ).all()
        payload["agent_tokens_revoked"] = {
            agent.id: revoke_tokens(session, agent) for agent in agents
        }
    evidence.record(session, "actor.updated", actor_id=admin.id, payload=payload)
    session.commit()
    return actor


@router.get("/{actor_id}/tokens", response_model=list[TokenInfo])
def list_tokens(actor_id: str, _: AdminDep, session: SessionDep) -> list[ApiToken]:
    return _tokens(session, _get(session, actor_id))


@router.post("/{actor_id}/tokens", status_code=status.HTTP_201_CREATED, response_model=TokenOut)
def create_token(
    actor_id: str,
    caller: AdminCallerDep,
    session: SessionDep,
    settings: SettingsDep,
    body: TokenCreate | None = None,
) -> TokenOut:
    admin = caller.actor
    expires_at = token_expiry(settings, body.expires_in_days if body else None)
    actor = _get(session, actor_id)
    initial_owner_id = actor.owner_id if actor.kind is ActorKind.AGENT else None
    _lock_actors(session, actor.id, initial_owner_id, sign_in=caller.sign_in)
    actor = _get(session, actor_id, for_update=True)
    _refuse_bootstrap_admin(session, actor)
    if actor.disabled:
        raise InvalidInputError("actor is disabled")
    if is_disabled(session, actor):
        raise InvalidInputError("the actor's owner is disabled")
    if actor.kind is ActorKind.AGENT and actor.owner_id != initial_owner_id:
        raise ConflictError("actor ownership changed during token issuance; retry")
    issuer = _own_credential_setter(session, caller) if actor.id == admin.id else admin
    token, row = issue_token(
        session, actor, issued_by=issuer, expires_at=expires_at, via_external_id=caller.sign_in
    )
    evidence.record(
        session,
        "token.issued",
        actor_id=admin.id,
        payload={"for_actor": actor.id, "expires_at": expires_at.isoformat()},
    )
    session.commit()
    return TokenOut(token=token, expires_at=row.expires_at)


@router.delete("/{actor_id}/tokens", response_model=RevokedOut)
def revoke_actor_tokens(actor_id: str, admin: AdminDep, session: SessionDep) -> RevokedOut:
    actor = _get(session, actor_id, for_update=True)
    if actor.id == admin.id:
        raise InvalidInputError("rotate your own token with POST /v1/actors/me/tokens instead")
    _refuse_bootstrap_admin(session, actor)
    count = revoke_tokens(session, actor)
    evidence.record(
        session, "token.revoked", actor_id=admin.id, payload={"for_actor": actor.id, "count": count}
    )
    session.commit()
    return RevokedOut(revoked=count)


def _check_enrollable(session: Session, settings: Settings, body: ActorCreate) -> None:
    if not settings.allow_enrolled_tokens:
        raise InvalidInputError(
            "enrolled tokens are off: sign in with OIDC, or set WEIRKEY_ALLOW_ENROLLED_TOKENS=true "
            "after reading its risks in docs/security.md"
        )
    if body.kind is not ActorKind.HUMAN:
        raise InvalidInputError("only humans enroll tokens; an agent's token comes from an admin")
    taken = session.scalars(
        select(ApiToken.id).where(ApiToken.token_hash == body.token_sha256)
    ).first()
    if taken is not None:
        raise ConflictError("that token is already in use: make a new one with weirkey token new")


def _refuse_bootstrap_admin(session: Session, actor: Actor) -> None:
    """Its only credential is WEIRKEY_BOOTSTRAP_ADMIN_TOKEN, so unsetting that retires it, and
    revokes every token it minted. Revoking or disabling it here would leave those working."""
    if is_bootstrap_admin(session, actor):
        raise InvalidInputError(
            "the bootstrap admin's only token is WEIRKEY_BOOTSTRAP_ADMIN_TOKEN; change that "
            "variable to rotate it, or unset it to retire the bootstrap admin"
        )


def _refuse_linking_with_bootstrap_chain(session: Session, caller: Caller) -> None:
    """Whoever holds the bootstrap token could have used a token it minted, so only the
    bootstrap admin itself links sign-ins with one: it then stays their visible linker after
    the token is unset, instead of an admin it set up."""
    if minted_with_bootstrap_token(session, caller.token) and not is_bootstrap_admin(
        session, caller.actor
    ):
        raise InvalidInputError(
            "this token was minted with WEIRKEY_BOOTSTRAP_ADMIN_TOKEN, so it can't link "
            "sign-ins; link them with the bootstrap token, or sign in and use a token minted "
            "through your sign-in"
        )


def _own_credential_setter(session: Session, caller: Caller) -> Actor:
    """Who set up the caller's token or sign-in. What an admin mints or links for itself stays
    theirs, as with rotating, so it never counts as independently the admin's own."""
    controller = credential_controller(caller.actor, caller.token)
    setter = session.get(Actor, controller) if controller not in (None, ANY_ADMIN) else None
    if setter is None:
        raise InvalidInputError(
            "Weirkey doesn't know who set up the credential you're using; ask another admin to "
            "issue your token or link your sign-in"
        )
    return setter


def _tokens(session: Session, actor: Actor) -> list[ApiToken]:
    return list(
        session.scalars(
            select(ApiToken).where(ApiToken.actor_id == actor.id).order_by(ApiToken.created_at)
        )
    )


def _lock_actors(session: Session, *actor_ids: str | None, sign_in: str | None = None) -> None:
    """Lock multiple Actor rows in ascending primary-key order to prevent PostgreSQL deadlocks."""
    ids = {aid for aid in actor_ids if aid is not None}
    sign_in_id: str | None = None
    if sign_in is not None:
        sign_in_id = session.scalars(
            select(Actor.id).where(Actor.external_id == sign_in)
        ).one_or_none()
        if sign_in_id is None:
            raise ConflictError("the sign-in this token would come from is no longer linked")
        ids.add(sign_in_id)
    if not ids:
        return
    locked = {
        row.id: row
        for row in session.scalars(
            select(Actor)
            .where(Actor.id.in_(sorted(ids)))
            .order_by(Actor.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    }
    if sign_in is not None and (
        sign_in_id not in locked or locked[sign_in_id].external_id != sign_in
    ):
        raise ConflictError("the sign-in this token would come from is no longer linked")


def _get(session: Session, actor_id: str, for_update: bool = False) -> Actor:
    # FOR NO KEY UPDATE: rows that reference the actor (tokens, evidence) can still be inserted.
    lock = {"key_share": True} if for_update else None
    actor = session.get(Actor, actor_id, with_for_update=lock, populate_existing=for_update)
    if actor is None:
        raise NotFoundError("actor not found")
    return actor


def _check_external_id_free(session: Session, external_id: str | None) -> None:
    if (
        external_id is not None
        and session.scalars(select(Actor).where(Actor.external_id == external_id)).first()
    ):
        raise ConflictError(f"an actor with external_id {external_id} already exists")


def _check_owner(session: Session, owner_id: str | None, kind: ActorKind) -> None:
    if owner_id is None:
        return
    # Lock the owner row so a concurrent disable of that owner serializes with creation/transfer
    # and cannot miss revoking this agent's tokens on PostgreSQL.
    owner = session.get(
        Actor, owner_id, with_for_update={"key_share": True}, populate_existing=True
    )
    if owner is None or owner.kind is not ActorKind.HUMAN:
        raise InvalidInputError("owner_id must reference a human actor")
    if owner.disabled and kind is ActorKind.AGENT:
        raise InvalidInputError("owner is disabled")
