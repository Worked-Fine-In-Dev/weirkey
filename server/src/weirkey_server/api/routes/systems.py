from fastapi import APIRouter, Request, status
from sqlalchemy import select

from weirkey_server import evidence
from weirkey_server.api.deps import ActorDep, AdminDep, ExecutorsDep, SessionDep
from weirkey_server.connectors import RUNNERS
from weirkey_server.errors import ConflictError, InvalidInputError
from weirkey_server.execution import is_name_list
from weirkey_server.models import System
from weirkey_server.schemas import SystemCreate, SystemOut

router = APIRouter(prefix="/v1/systems", tags=["systems"])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SystemOut)
def create_system(
    body: SystemCreate,
    admin: AdminDep,
    session: SessionDep,
    executors: ExecutorsDep,
    request: Request,
) -> System:
    # Kinds no connector serves stay allowed: their requests can be asked for and approved.
    if body.kind in request.app.state.known_connectors and body.kind not in executors:
        enabled = ", ".join(sorted(executors)) or "none"
        raise InvalidInputError(
            f"the {body.kind} connector is not enabled on this server (enabled: {enabled})"
        )
    runner = body.config.get("runner") if body.kind == "terraform" else None
    runners = next((c.runners for c in request.app.state.connectors if c.name == "terraform"), ())
    if isinstance(runner, str) and runner in RUNNERS and runner not in (runners or ()):
        raise InvalidInputError(f"the Terraform runner {runner} is not enabled on this server")
    for key in ("namespaces", "workspaces"):
        if body.config.get(key) is not None and not is_name_list(body.config[key]):
            raise InvalidInputError(f'config.{key} must be a list of names, e.g. ["staging"]')
    if (
        body.kind in ("ack", "aso", "kcc", "crossplane")
        and body.config.get("managed_labels") is not None
    ):
        from weirkey_server.controllers import parse_managed_labels

        parse_managed_labels(body.config["managed_labels"])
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
