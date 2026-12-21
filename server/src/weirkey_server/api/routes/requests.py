from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Query, status

from weirkey_server import execution, lifecycle
from weirkey_server.api.deps import (
    ActorDep,
    CallerDep,
    DecidingCallerDep,
    ExecutorsDep,
    NotifierDep,
    PolicyDep,
    ProposerDep,
    SessionDep,
    SettingsDep,
)
from weirkey_server.models import AccessRequest, RequestStatus
from weirkey_server.schemas import (
    ApprovalCreate,
    CredentialOut,
    RequestCreate,
    RequestOut,
    ScopeUpdate,
)
from weirkey_server.slack import ApprovalCard, Notifier

router = APIRouter(prefix="/v1/requests", tags=["requests"])


def notify_if_pending(
    background: BackgroundTasks, notifier: Notifier | None, req: AccessRequest
) -> None:
    """Tell approvers after the response is sent, so a slow chat service never delays it."""
    if notifier is not None and req.status is RequestStatus.PENDING_APPROVAL:
        background.add_task(notifier.pending_approval, ApprovalCard.from_request(req))


@router.post("", status_code=status.HTTP_201_CREATED, response_model=RequestOut)
def submit_request(
    body: RequestCreate,
    caller: CallerDep,
    session: SessionDep,
    policy: PolicyDep,
    proposer: ProposerDep,
    settings: SettingsDep,
    notifier: NotifierDep,
    background: BackgroundTasks,
) -> AccessRequest:
    actor = caller.actor
    controlled_by = lifecycle.credential_controller(actor, caller.token)
    req = lifecycle.submit(session, actor, body, policy, settings, proposer, controlled_by)
    session.commit()
    session.refresh(req)
    notify_if_pending(background, notifier, req)
    return req


@router.get("", response_model=list[RequestOut])
def list_requests(
    actor: ActorDep,
    session: SessionDep,
    status: RequestStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    mine: Annotated[bool, Query(description="Only requests you made or that are for you")] = False,
) -> list[AccessRequest]:
    reqs = lifecycle.list_requests(session, actor, status, limit, mine)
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
    caller: DecidingCallerDep,
    session: SessionDep,
    policy: PolicyDep,
    settings: SettingsDep,
    notifier: NotifierDep,
    background: BackgroundTasks,
) -> AccessRequest:
    actor = caller.actor
    req = lifecycle.load_for_update(session, actor, request_id)
    controlled_by = lifecycle.credential_controller(actor, caller.token)
    lifecycle.set_scope(
        session, actor, req, body.system_id, body.scope, policy, settings, controlled_by
    )
    session.commit()
    session.refresh(req)
    notify_if_pending(background, notifier, req)
    return req


@router.post("/{request_id}/approvals", response_model=RequestOut)
def approve(
    request_id: str, body: ApprovalCreate, caller: DecidingCallerDep, session: SessionDep
) -> AccessRequest:
    actor = caller.actor
    req = lifecycle.load_for_update(session, actor, request_id)
    controlled_by = lifecycle.credential_controller(actor, caller.token)
    lifecycle.approve(session, actor, req, body.verdict, body.comment, controlled_by=controlled_by)
    session.commit()
    session.refresh(req)
    return req


@router.post("/{request_id}/cancel", response_model=RequestOut)
def cancel(
    request_id: str, caller: DecidingCallerDep, session: SessionDep, executors: ExecutorsDep
) -> AccessRequest:
    req = execution.cancel(session, caller.actor, request_id, executors, caller.token)
    session.refresh(req)
    return req


@router.post("/{request_id}/execute", response_model=RequestOut)
def execute(
    request_id: str, caller: DecidingCallerDep, session: SessionDep, executors: ExecutorsDep
) -> AccessRequest:
    """Have Weirkey make the approved change itself (restart, scale). No credentials are issued."""
    req = execution.run(session, caller.actor, request_id, executors, caller.token)
    session.refresh(req)
    return req


@router.post(
    "/{request_id}/credentials", status_code=status.HTTP_201_CREATED, response_model=CredentialOut
)
def issue_credentials(
    request_id: str, caller: DecidingCallerDep, session: SessionDep, executors: ExecutorsDep
) -> CredentialOut:
    req, credential = execution.issue(session, caller.actor, request_id, executors, caller.token)
    session.refresh(req)
    return CredentialOut(
        request=RequestOut.model_validate(req),
        kind=credential.kind,
        expires_at=credential.expires_at,
        kubeconfig=credential.secret,
        resources=list(credential.resources),
    )
