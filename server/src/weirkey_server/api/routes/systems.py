from fastapi import APIRouter, status
from sqlalchemy import select

from weirkey_server import evidence
from weirkey_server.api.deps import ActorDep, AdminDep, SessionDep
from weirkey_server.errors import ConflictError
from weirkey_server.models import System
from weirkey_server.schemas import SystemCreate, SystemOut

router = APIRouter(prefix="/v1/systems", tags=["systems"])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SystemOut)
def create_system(body: SystemCreate, admin: AdminDep, session: SessionDep) -> System:
    if session.scalars(select(System).where(System.name == body.name)).first():
        raise ConflictError(f"system {body.name} already exists")
    system = System(**body.model_dump())
    session.add(system)
    session.flush()
    evidence.record(
        session,
        "system.created",
        actor_id=admin.id,
        payload=SystemOut.model_validate(system).model_dump(mode="json"),
    )
    session.commit()
    return system


@router.get("", response_model=list[SystemOut])
def list_systems(_: ActorDep, session: SessionDep) -> list[System]:
    return list(session.scalars(select(System).order_by(System.name)))
