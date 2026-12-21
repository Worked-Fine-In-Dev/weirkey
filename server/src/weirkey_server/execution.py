"""Carry out approved requests: run the change, or issue and revoke short-lived credentials.

Actions whose effect credentials can't narrow enough (a deployment patch can change anything in
it) are run by Weirkey itself, exactly as approved; the plan's "mode" is then "run".

Executor calls reach real infrastructure, so they never run inside a database transaction:
each operation records its intent, commits, calls the executor, then records the outcome.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from weirkey_server import evidence, lifecycle
from weirkey_server.errors import ConflictError, ExecutorError, ForbiddenError, InvalidInputError
from weirkey_server.models import AccessRequest, Actor, ApiToken, RequestStatus, utcnow

S = RequestStatus
log = logging.getLogger(__name__)
CLEANUP_PENDING = "cleanup_pending"
# How long past its window a change Weirkey is making may still finish before the sweeper
# gives up on it, so a slow but successful change isn't recorded as failed.
RUN_GRACE = timedelta(minutes=5)


@dataclass(frozen=True)
class Grant:
    """Everything an executor needs, copied out of the database so no session is held."""

    request_id: str
    system_name: str
    system_config: dict[str, Any]
    scope: dict[str, Any]
    expires_at: datetime
    # Executors making several changes check this between them; True once the request was
    # cancelled, so changes not started yet are skipped.
    cancelled: Callable[[], bool] = field(default=lambda: False, compare=False, repr=False)


@dataclass(frozen=True)
class Credential:
    kind: str
    secret: str
    expires_at: datetime
    # What the credential reaches, like "pod/payments-7d9f8-abcde", so the holder can find it.
    resources: tuple[str, ...] = ()


class Executor(Protocol):
    def plan(self, grant: Grant) -> dict[str, Any]:
        """Check the grant and describe what will be created. No side effects."""
        ...

    def issue(self, grant: Grant, plan: dict[str, Any]) -> Credential:
        """Create the access described by `plan`. Clean up and raise on failure."""
        ...

    def revoke(self, plan: dict[str, Any]) -> None:
        """Remove the access described by `plan`. Idempotent; nothing to do for "run" plans."""
        ...

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        """Make the change described by a "run" plan and return what changed."""
        ...


def runs_itself(plan: dict[str, Any]) -> bool:
    return plan.get("mode") == "run"


def is_name_list(value: Any) -> bool:
    """Whether a system's allowlist (e.g. `namespaces`) is a list of names; `in` on a string
    would match any part of it."""
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _locked(session: Session, request_id: str) -> AccessRequest | None:
    # populate_existing: the session keeps objects across commits, so reread the row itself.
    return session.get(AccessRequest, request_id, with_for_update=True, populate_existing=True)


def _grant(req: AccessRequest) -> Grant:
    assert req.system is not None and req.scope is not None  # noqa: S101 - approved requests are scoped
    assert req.expires_at is not None  # noqa: S101
    return Grant(
        request_id=req.id,
        system_name=req.system.name,
        system_config=dict(req.system.config or {}),
        scope=dict(req.scope),
        expires_at=req.expires_at,
    )


def _cancelled(session: Session, request_id: str) -> Callable[[], bool]:
    def check() -> bool:
        stmt = select(AccessRequest.status).where(AccessRequest.id == request_id)
        status = session.scalar(stmt)
        session.rollback()  # never hold a transaction while the executor works
        return status is not S.EXECUTING

    return check


def _executor_for(req: AccessRequest, executors: dict[str, Executor]) -> Executor:
    kind = req.system.kind if req.system else None
    executor = executors.get(kind or "")
    if executor is None:
        raise InvalidInputError(f"no connector for systems of kind {kind!r} is enabled here")
    return executor


def _check_independent_of_approvers(
    session: Session, actor: Actor, token: ApiToken | None, req: AccessRequest
) -> None:
    """Refuse a credential that an approver, or anyone who could have made their approval,
    could use. Otherwise whoever approved could mint the requester a token and collect or run
    the access they approved themselves."""
    approver_side: set[str] = set()
    for a in req.approvals:
        if a.credential_controller_ids is None:
            # Made before Weirkey recorded the approval's credential: it could have been any of
            # the approver's, so count everyone who could ever act as them.
            approver_side |= lifecycle.controller_closure(session, [a.approver_id])
        else:
            approver_side.add(a.approver_id)
            approver_side |= lifecycle.controller_closure(session, a.credential_controller_ids)
    caller_side = lifecycle.controller_closure(
        session, [lifecycle.credential_controller(actor, token)]
    )
    if lifecycle._overlap(session, caller_side, approver_side):
        raise ForbiddenError(
            "segregation of duties: someone who approved this request, or who issued the token "
            "or linked the sign-in an approver used, issued the token or linked the sign-in "
            "you are using, directly or through an admin they set up; use a credential they "
            "don't control"
        )


def _token_payload(token: ApiToken | None) -> dict[str, str | None]:
    return {
        "token_id": token.id if token else None,
        "token_issued_by_id": token.issued_by_id if token else None,
    }


def issue(
    session: Session,
    actor: Actor,
    request_id: str,
    executors: dict[str, Executor],
    token: ApiToken | None = None,
) -> tuple[AccessRequest, Credential]:
    """``token`` is the caller's API token; None when signed in without one."""
    req = lifecycle.load_for_update(session, actor, request_id)
    if actor.id not in (req.requester_id, req.on_behalf_of_id):
        raise ForbiddenError("only the requester can collect credentials")
    _check_independent_of_approvers(session, actor, token, req)
    if req.status is not S.APPROVED:
        raise ConflictError(f"request is {req.status}, not approved")
    executor = _executor_for(req, executors)
    grant = _grant(req)
    plan = executor.plan(grant)
    if runs_itself(plan):
        raise ConflictError(
            f"Weirkey runs {grant.scope['action']} itself and issues no credentials; "
            f"POST /v1/requests/{request_id}/execute"
        )
    req.execution = plan
    lifecycle.transition(session, req, S.EXECUTING, actor.id, plan=plan)
    session.commit()

    try:
        credential = executor.issue(grant, plan)
    except ExecutorError as exc:
        cleaned = _try_revoke(executor, plan, request_id)
        req = _locked(session, request_id) or req
        if not cleaned:
            req.execution = {**plan, CLEANUP_PENDING: True}
        lifecycle.transition(session, req, S.FAILED, None, error=exc.detail)
        session.commit()
        raise

    req = _locked(session, request_id) or req
    if req.status is not S.EXECUTING:
        # Cancelled while the credential was being made: take it back before anyone sees it.
        session.rollback()
        if not _try_revoke(executor, plan, request_id):
            req = _locked(session, request_id) or req
            req.execution = {**plan, CLEANUP_PENDING: True}
            session.commit()
        raise ConflictError(f"request is {req.status}, not executing")
    req.execution = {**plan, "credential_expires_at": credential.expires_at.isoformat()}
    evidence.record(
        session,
        "credential.issued",
        request_id=req.id,
        actor_id=actor.id,
        payload={
            "kind": credential.kind,
            "expires_at": credential.expires_at.isoformat(),
            "resources": list(credential.resources),
            **_token_payload(token),
        },
    )
    session.commit()
    return req, credential


def run(
    session: Session,
    actor: Actor,
    request_id: str,
    executors: dict[str, Executor],
    token: ApiToken | None = None,
) -> AccessRequest:
    """Make the approved change, exactly as scoped. The request completes when it is done."""
    req = lifecycle.load_for_update(session, actor, request_id)
    if actor.id not in (req.requester_id, req.on_behalf_of_id):
        raise ForbiddenError("only the requester can run the request")
    _check_independent_of_approvers(session, actor, token, req)
    if req.status is not S.APPROVED:
        raise ConflictError(f"request is {req.status}, not approved")
    executor = _executor_for(req, executors)
    grant = _grant(req)
    plan = executor.plan(grant)
    if not runs_itself(plan):
        raise ConflictError(
            f"{grant.scope['action']} is not run by Weirkey; collect credentials instead"
        )
    req.execution = plan
    lifecycle.transition(session, req, S.EXECUTING, actor.id, plan=plan)
    session.commit()

    try:
        result = executor.run(replace(grant, cancelled=_cancelled(session, request_id)), plan)
    except ExecutorError as exc:
        req = _locked(session, request_id) or req
        if req.status is S.EXECUTING:
            lifecycle.transition(session, req, S.FAILED, None, error=exc.detail)
        else:
            evidence.record(
                session,
                "action.failed",
                request_id=req.id,
                actor_id=None,
                payload={"error": exc.detail},
            )
        session.commit()
        raise

    req = _locked(session, request_id) or req
    # Record the change even if the request was cancelled meanwhile: it happened.
    evidence.record(
        session,
        "action.executed",
        request_id=req.id,
        actor_id=actor.id,
        payload={**result, **_token_payload(token)},
    )
    req.execution = {**plan, "result": result}
    if req.status is S.EXECUTING:
        lifecycle.transition(session, req, S.COMPLETED, actor.id, reason="action executed")
    session.commit()
    return req


def _try_revoke(executor: Executor, plan: dict[str, Any], request_id: str) -> bool:
    try:
        executor.revoke(plan)
    except Exception:
        log.exception(
            "could not clean up access for request %s; the sweeper will retry", request_id
        )
        return False
    return True


def _clean_up(session: Session, request_id: str, executors: dict[str, Executor]) -> None:
    """Retry removing access left behind by a failed or cancelled issue."""
    req = session.get(AccessRequest, request_id, populate_existing=True)
    if req is None or not (req.execution or {}).get(CLEANUP_PENDING):
        return
    executor = _executor_for(req, executors)
    plan = {k: v for k, v in (req.execution or {}).items() if k != CLEANUP_PENDING}
    session.rollback()
    executor.revoke(plan)

    req = _locked(session, request_id)
    if req is None or not (req.execution or {}).get(CLEANUP_PENDING):
        session.rollback()
        return
    req.execution = plan
    evidence.record(
        session,
        "credential.revoked",
        request_id=req.id,
        actor_id=None,
        payload={"reason": "cleanup after unfinished issue"},
    )
    session.commit()


def _revoke(
    session: Session,
    request_id: str,
    executors: dict[str, Executor],
    actor: Actor | None,
    to: RequestStatus,
    reason: str,
    token: ApiToken | None = None,
) -> AccessRequest | None:
    """Revoke outside any transaction, then record it. Returns None if the request moved on."""
    req = session.get(AccessRequest, request_id, populate_existing=True)
    if req is None or req.status is not S.EXECUTING:
        return None
    executor = _executor_for(req, executors)
    while True:
        plan = dict(req.execution or {})
        session.rollback()
        executor.revoke(plan)

        req = _locked(session, request_id)
        if req is None or req.status is not S.EXECUTING:
            return None
        if (req.execution or {}) == plan:
            break
        # An issue finished while we were revoking and may have created access; revoke again.
    actor_id = actor.id if actor else None
    event = "credential.revoked"
    if runs_itself(plan):
        # Nothing was handed out. A run still executing past its window means Weirkey stopped
        # mid-change (or never started it), so it can't be called completed.
        event = "action.unconfirmed"
        if to is S.COMPLETED:
            to = S.FAILED
            reason = "Weirkey stopped before confirming the change; check the deployments"
    payload: dict[str, Any] = {"reason": reason}
    if actor is not None:
        payload.update(_token_payload(token))
    evidence.record(session, event, request_id=req.id, actor_id=actor_id, payload=payload)
    lifecycle.transition(session, req, to, actor_id, reason=reason)
    session.commit()
    return req


def cancel(
    session: Session,
    actor: Actor,
    request_id: str,
    executors: dict[str, Executor],
    token: ApiToken | None = None,
) -> AccessRequest:
    req = lifecycle.load_for_update(session, actor, request_id)
    if req.status is not S.EXECUTING:
        lifecycle.cancel(session, actor, req)
        session.commit()
        return req
    lifecycle.check_can_cancel(actor, req)
    done = _revoke(session, request_id, executors, actor, S.CANCELLED, "cancelled", token)
    if done is None:
        req = session.get(AccessRequest, request_id, populate_existing=True) or req
        raise ConflictError(f"request is {req.status}, not executing")
    return done


def recover(executors: dict[str, Executor]) -> None:
    """Undo what runs that stopped midway left on the systems, for executors that can."""
    for kind, executor in executors.items():
        undo = getattr(executor, "recover", None)
        if undo is None:
            continue
        try:
            undo()
        except Exception:
            log.exception(
                "could not recover runs of %s left by a stopped Weirkey; will retry", kind
            )


def sweep(factory: sessionmaker[Session], executors: dict[str, Executor]) -> None:
    """Expire lapsed approvals and revoke credentials whose window has ended."""
    now = utcnow()
    with factory() as session:
        stmt = select(AccessRequest.id).where(
            AccessRequest.status.in_([S.APPROVED, S.EXECUTING]), AccessRequest.expires_at <= now
        )
        due = list(session.scalars(stmt))
        leftovers = select(AccessRequest.id, AccessRequest.execution).where(
            AccessRequest.status.in_([S.FAILED, S.CANCELLED]),
            AccessRequest.execution.is_not(None),
        )
        stranded = [
            rid for rid, ex in session.execute(leftovers) if (ex or {}).get(CLEANUP_PENDING)
        ]
        session.rollback()
        for request_id in due:
            try:
                req = _locked(session, request_id)
                if req is not None and lifecycle.expire_if_due(session, req):
                    session.commit()
                    continue
                if req is not None and _still_running(req, now):
                    session.rollback()
                    continue
                session.rollback()
                _revoke(session, request_id, executors, None, S.COMPLETED, "access window ended")
            except Exception:
                session.rollback()
                log.exception("could not end access for request %s; will retry", request_id)
        # After expiries, so a stalled cleanup can't delay ending live access.
        for request_id in stranded:
            try:
                _clean_up(session, request_id, executors)
            except Exception:
                session.rollback()
                log.exception("could not clean up request %s; will retry", request_id)
        recover(executors)


def _still_running(req: AccessRequest, now: datetime) -> bool:
    return (
        req.status is S.EXECUTING
        and runs_itself(req.execution or {})
        and req.expires_at is not None
        and now - lifecycle._as_utc(req.expires_at) < RUN_GRACE
    )
