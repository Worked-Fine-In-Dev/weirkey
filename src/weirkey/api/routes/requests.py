from typing import Annotated

from fastapi import APIRouter, Query, status
from sqlalchemy.orm import Session

from weirkey import lifecycle
from weirkey.api.deps import (
    ActorDep,
    PolicyDep,
    ProposerDep,
    SessionDep,
    SettingsDep,
    TokenDep,
)
from weirkey.models import AccessRequest, Actor, RequestStatus
from weirkey.schemas import ApprovalCreate, RequestCreate, RequestOut, ScopeUpdate

router = APIRouter(prefix="/v1/requests", tags=["requests"])


def _load_for_update(session: Session, actor: Actor, request_id: str) -> AccessRequest:
    """Lock the request and record a lapsed approval before any state change is attempted."""
    req = lifecycle.get_request(session, actor, request_id, for_update=True)
    if lifecycle.expire_if_due(session, req):
        session.commit()
        req = lifecycle.get_request(session, actor, request_id, for_update=True)
    return req


@router.post("", status_code=status.HTTP_201_CREATED, response_model=RequestOut)
def submit_request(
    body: RequestCreate,
    actor: ActorDep,
    session: SessionDep,
    policy: PolicyDep,
    proposer: ProposerDep,
    settings: SettingsDep,
) -> AccessRequest:
    req = lifecycle.submit(session, actor, body, policy, settings, proposer)
    session.commit()
    session.refresh(req)
    return req


@router.get("", response_model=list[RequestOut])
def list_requests(
    actor: ActorDep,
    session: SessionDep,
    status: RequestStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[AccessRequest]:
    reqs = lifecycle.list_requests(session, actor, status, limit)
    expired = False
    for r in reqs:
        if lifecycle.expire_if_due(session, r):
            session.commit()
            expired = True
    if expired and status is not None:
        reqs = [r for r in reqs if r.status is status]
    return reqs


@router.get("/{request_id}", response_model=RequestOut)
def get_request(request_id: str, actor: ActorDep, session: SessionDep) -> AccessRequest:
    req = lifecycle.get_request(session, actor, request_id)
    if lifecycle.expire_if_due(session, req):
        session.commit()
    return req


@router.post("/{request_id}/scope", response_model=RequestOut)
def set_scope(
    request_id: str,
    body: ScopeUpdate,
    actor: ActorDep,
    session: SessionDep,
    policy: PolicyDep,
    settings: SettingsDep,
) -> AccessRequest:
    req = _load_for_update(session, actor, request_id)
    lifecycle.set_scope(session, actor, req, body.system_id, body.scope, policy, settings)
    session.commit()
    session.refresh(req)
    return req


@router.post("/{request_id}/approvals", response_model=RequestOut)
def approve(
    request_id: str, body: ApprovalCreate, token: TokenDep, session: SessionDep
) -> AccessRequest:
    actor = token.actor
    req = _load_for_update(session, actor, request_id)
    lifecycle.approve(session, actor, req, body.verdict, body.comment, token.issued_by_id)
    session.commit()
    session.refresh(req)
    return req


@router.post("/{request_id}/cancel", response_model=RequestOut)
def cancel(request_id: str, actor: ActorDep, session: SessionDep) -> AccessRequest:
    req = _load_for_update(session, actor, request_id)
    lifecycle.cancel(session, actor, req)
    session.commit()
    session.refresh(req)
    return req
