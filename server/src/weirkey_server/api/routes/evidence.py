from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import select

from weirkey_server import evidence, lifecycle
from weirkey_server.api.deps import ActorDep, AdminDep, SessionDep
from weirkey_server.errors import ForbiddenError
from weirkey_server.models import EvidenceEvent
from weirkey_server.schemas import EvidenceOut, VerifyOut

router = APIRouter(prefix="/v1/evidence", tags=["evidence"])


@router.get("", response_model=list[EvidenceOut])
def list_evidence(
    actor: ActorDep,
    session: SessionDep,
    request_id: str | None = None,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> list[EvidenceEvent]:
    if request_id is None:
        if not actor.is_admin:
            raise ForbiddenError("non-admins must filter by request_id")
    else:
        lifecycle.get_request(session, actor, request_id)
    stmt = (
        select(EvidenceEvent)
        .where(EvidenceEvent.seq > after_seq)
        .order_by(EvidenceEvent.seq)
        .limit(limit)
    )
    if request_id is not None:
        stmt = stmt.where(EvidenceEvent.request_id == request_id)
    return list(session.scalars(stmt))


@router.get("/verify", response_model=VerifyOut)
def verify(_: AdminDep, session: SessionDep) -> VerifyOut:
    result = evidence.verify_chain(session)
    return VerifyOut(**result.__dict__)
