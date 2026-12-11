from fastapi import APIRouter, status
from sqlalchemy import select

from weirkey_server import evidence
from weirkey_server.api.deps import ActorDep, AdminDep, SessionDep
from weirkey_server.auth import issue_token
from weirkey_server.errors import ConflictError, InvalidInputError, NotFoundError
from weirkey_server.models import Actor, ActorKind
from weirkey_server.schemas import ActorCreate, ActorOut, ActorWithToken, TokenOut

router = APIRouter(prefix="/v1/actors", tags=["actors"])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=ActorWithToken)
def create_actor(body: ActorCreate, admin: AdminDep, session: SessionDep) -> ActorWithToken:
    if (
        body.external_id is not None
        and session.scalars(select(Actor).where(Actor.external_id == body.external_id)).first()
    ):
        raise ConflictError(f"an actor with external_id {body.external_id} already exists")
    if body.owner_id is not None:
        owner = session.get(Actor, body.owner_id)
        if owner is None or owner.kind is not ActorKind.HUMAN:
            raise InvalidInputError("owner_id must reference a human actor")
    actor = Actor(**body.model_dump())
    session.add(actor)
    session.flush()
    token = issue_token(session, actor)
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


@router.post("/{actor_id}/tokens", status_code=status.HTTP_201_CREATED, response_model=TokenOut)
def create_token(actor_id: str, admin: AdminDep, session: SessionDep) -> TokenOut:
    actor = session.get(Actor, actor_id)
    if actor is None:
        raise NotFoundError("actor not found")
    token = issue_token(session, actor)
    evidence.record(session, "token.issued", actor_id=admin.id, payload={"for_actor": actor.id})
    session.commit()
    return TokenOut(token=token)
