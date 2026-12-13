from fastapi import APIRouter, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from weirkey_server import evidence
from weirkey_server.api.deps import ActorDep, AdminDep, SessionDep, TokenDep
from weirkey_server.auth import is_disabled, issue_token, record_control, revoke_tokens
from weirkey_server.errors import ConflictError, InvalidInputError, NotFoundError
from weirkey_server.models import Actor, ActorKind
from weirkey_server.schemas import (
    ActorCreate,
    ActorOut,
    ActorUpdate,
    ActorWithToken,
    RevokedOut,
    TokenOut,
)

router = APIRouter(prefix="/v1/actors", tags=["actors"])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=ActorWithToken)
def create_actor(body: ActorCreate, admin: AdminDep, session: SessionDep) -> ActorWithToken:
    _check_external_id_free(session, body.external_id)
    if body.owner_id is not None:
        owner = session.get(Actor, body.owner_id)
        if owner is None or owner.kind is not ActorKind.HUMAN:
            raise InvalidInputError("owner_id must reference a human actor")
        if owner.disabled and body.kind is ActorKind.AGENT:
            raise InvalidInputError("owner is disabled")
    actor = Actor(
        **body.model_dump(),
        created_by_id=admin.id,
        external_id_set_by_id=admin.id if body.external_id else None,
    )
    session.add(actor)
    session.flush()
    record_control(session, actor, admin, "created")
    if actor.external_id:
        record_control(session, actor, admin, "external_id", actor.external_id)
    token = issue_token(session, actor, issued_by=admin)
    evidence.record(
        session,
        "actor.created",
        actor_id=admin.id,
        payload={"actor": ActorOut.model_validate(actor).model_dump(mode="json")},
    )
    session.commit()
    return ActorWithToken(**ActorOut.model_validate(actor).model_dump(), token=token)


@router.get("", response_model=list[ActorOut])
def list_actors(_: AdminDep, session: SessionDep) -> list[Actor]:
    return list(session.query(Actor).order_by(Actor.created_at))


@router.get("/me", response_model=ActorOut)
def me(actor: ActorDep) -> Actor:
    return actor


@router.post("/me/tokens", status_code=status.HTTP_201_CREATED, response_model=TokenOut)
def rotate_my_token(actor: ActorDep, current: TokenDep, session: SessionDep) -> TokenOut:
    """Replace every token you hold with a new one.

    The new token keeps the issuer of the one used to rotate: whoever minted your token could
    have rotated it too, so rotating never makes it count as independently yours.
    """
    issuer = session.get(Actor, current.issued_by_id) if current.issued_by_id else None
    revoke_tokens(session, actor)
    token = issue_token(session, actor, issued_by=issuer or actor)
    evidence.record(session, "token.rotated", actor_id=actor.id, payload={"for_actor": actor.id})
    session.commit()
    return TokenOut(token=token)


@router.patch("/{actor_id}", response_model=ActorOut)
def update_actor(actor_id: str, body: ActorUpdate, admin: AdminDep, session: SessionDep) -> Actor:
    # Locked so a concurrent relink can't pair one admin's external_id with another's attribution.
    actor = _get(session, actor_id, for_update=True)
    changes = body.model_dump(exclude_unset=True)
    if "external_id" in changes and changes["external_id"] != actor.external_id:
        _check_external_id_free(session, changes["external_id"])
        actor.external_id_set_by_id = admin.id if changes["external_id"] else None
    elif changes.get("external_id") and actor.external_id_set_by_id is None:
        actor.external_id_set_by_id = admin.id  # re-linked: it was linked before we recorded who
    if changes.get("external_id"):
        record_control(session, actor, admin, "external_id", changes["external_id"])
    if changes.get("is_approver") and actor.kind is not ActorKind.HUMAN:
        raise InvalidInputError("agents cannot be approvers")
    if changes.get("disabled") and actor.id == admin.id:
        raise InvalidInputError("you cannot disable yourself")
    for field, value in changes.items():
        setattr(actor, field, value)
    payload: dict[str, object] = {"actor": actor.id, "changes": changes}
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


@router.post("/{actor_id}/tokens", status_code=status.HTTP_201_CREATED, response_model=TokenOut)
def create_token(actor_id: str, admin: AdminDep, session: SessionDep) -> TokenOut:
    actor = _get(session, actor_id)
    if actor.disabled:
        raise InvalidInputError("actor is disabled")
    if is_disabled(session, actor):
        raise InvalidInputError("the actor's owner is disabled")
    token = issue_token(session, actor, issued_by=admin)
    evidence.record(session, "token.issued", actor_id=admin.id, payload={"for_actor": actor.id})
    session.commit()
    return TokenOut(token=token)


@router.delete("/{actor_id}/tokens", response_model=RevokedOut)
def revoke_actor_tokens(actor_id: str, admin: AdminDep, session: SessionDep) -> RevokedOut:
    actor = _get(session, actor_id)
    if actor.id == admin.id:
        raise InvalidInputError("rotate your own token with POST /v1/actors/me/tokens instead")
    count = revoke_tokens(session, actor)
    evidence.record(
        session, "token.revoked", actor_id=admin.id, payload={"for_actor": actor.id, "count": count}
    )
    session.commit()
    return RevokedOut(revoked=count)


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
