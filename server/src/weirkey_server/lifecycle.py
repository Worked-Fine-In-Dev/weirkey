"""Request lifecycle: submit -> scope -> policy decision -> approval (execution.py runs it)."""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from weirkey_server import evidence
from weirkey_server.bootstrap import (
    BOOTSTRAP_EXTERNAL_ID,
    bootstrap_admin,
    bootstrap_chain_is_live,
)
from weirkey_server.config import Settings
from weirkey_server.errors import ConflictError, ForbiddenError, InvalidInputError, NotFoundError
from weirkey_server.intake import Candidate, NoProposal, Outcome, Proposal, Proposer
from weirkey_server.models import (
    AccessRequest,
    Actor,
    ActorControl,
    ActorKind,
    AIProposal,
    ApiToken,
    Approval,
    ApprovalVerdict,
    DecisionOutcome,
    PolicyDecision,
    RequestStatus,
    System,
    utcnow,
)
from weirkey_server.policy import PolicyEngine, PolicyResult
from weirkey_server.schemas import RequestCreate, Scope

S = RequestStatus

TRANSITIONS: dict[RequestStatus, set[RequestStatus]] = {
    S.SUBMITTED: {S.SCOPED, S.CANCELLED},
    S.SCOPED: {S.PENDING_APPROVAL, S.APPROVED, S.DENIED, S.CANCELLED},
    S.PENDING_APPROVAL: {S.APPROVED, S.DENIED, S.CANCELLED},
    S.APPROVED: {S.EXECUTING, S.EXPIRED, S.CANCELLED},
    S.EXECUTING: {S.COMPLETED, S.FAILED, S.CANCELLED},
    S.DENIED: set(),
    S.COMPLETED: set(),
    S.FAILED: set(),
    S.EXPIRED: set(),
    S.CANCELLED: set(),
}


def transition(
    session: Session, req: AccessRequest, to: RequestStatus, actor_id: str | None, **extra: Any
) -> None:
    if to not in TRANSITIONS[req.status]:
        raise ConflictError(f"cannot move request from {req.status} to {to}")
    evidence.record(
        session,
        "request.status_changed",
        request_id=req.id,
        actor_id=actor_id,
        payload={"from": req.status.value, "to": to.value, **extra},
    )
    req.status = to


def _as_utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts


def _get_system(session: Session, system_id: str) -> System:
    system = session.get(System, system_id)
    if system is None:
        raise InvalidInputError(f"unknown system {system_id}")
    return system


def _check_scope(scope: Scope, settings: Settings) -> None:
    if scope.duration_seconds > settings.max_request_ttl_seconds:
        raise InvalidInputError(
            f"duration_seconds exceeds the maximum of {settings.max_request_ttl_seconds}"
        )


def can_view(actor: Actor, req: AccessRequest) -> bool:
    if actor.is_admin or actor.kind is ActorKind.HUMAN:
        return True
    return actor.id in (req.requester_id, req.on_behalf_of_id)


def get_request(
    session: Session, actor: Actor, request_id: str, *, for_update: bool = False
) -> AccessRequest:
    req = session.get(AccessRequest, request_id, with_for_update=for_update)
    if req is None or not can_view(actor, req):
        raise NotFoundError("request not found")
    return req


def list_requests(
    session: Session, actor: Actor, status: RequestStatus | None, limit: int, mine: bool = False
) -> list[AccessRequest]:
    stmt = select(AccessRequest).order_by(AccessRequest.created_at.desc()).limit(limit)
    if status is not None:
        stmt = stmt.where(AccessRequest.status == status)
    if mine or not (actor.is_admin or actor.kind is ActorKind.HUMAN):
        stmt = stmt.where(
            or_(AccessRequest.requester_id == actor.id, AccessRequest.on_behalf_of_id == actor.id)
        )
    return list(session.scalars(stmt))


def _is_due(req: AccessRequest) -> bool:
    return (
        req.status is S.APPROVED
        and req.expires_at is not None
        and _as_utc(req.expires_at) <= utcnow()
    )


def expire_if_due(session: Session, req: AccessRequest) -> bool:
    if not _is_due(req):
        return False
    # Lock the request before the evidence head, the same order as other state changes.
    session.refresh(req, with_for_update=True)
    if _is_due(req):
        transition(session, req, S.EXPIRED, None, reason="approval window elapsed")
        return True
    return False


def load_for_update(session: Session, actor: Actor, request_id: str) -> AccessRequest:
    """Lock the request and record a lapsed approval before any state change is attempted."""
    req = get_request(session, actor, request_id, for_update=True)
    if expire_if_due(session, req):
        session.commit()
        req = get_request(session, actor, request_id, for_update=True)
    return req


# A controller we can't name: a sign-in linked, or a request made, before Weirkey recorded who
# controls credentials. Any admin could have done it, so it conflicts with every admin.
ANY_ADMIN = "*"


def credential_controller(actor: Actor, token: ApiToken | None) -> str | None:
    """Who besides the actor could use this credential.

    For an API token, the admin who minted it. For a Slack, OIDC or Backstage sign-in (no
    token), the admin who last set the actor's external_id, since they chose which login it is.
    """
    if token is not None:
        return token.issued_by_id
    if actor.external_id and actor.external_id_set_by_id is None:
        return ANY_ADMIN
    return actor.external_id_set_by_id


def _identity_controllers(session: Session, actor: Actor) -> set[str]:
    """Who else could act as ``actor`` now or could have before: whoever created it, minted any
    of its tokens (even revoked ones, which were usable while live) or ever set its external_id
    (even if since relinked or unlinked, since they could act as it in between)."""
    found: set[str | None] = {actor.created_by_id}
    found.update(
        c or ANY_ADMIN
        for c in session.scalars(
            select(ActorControl.controller_id).where(ActorControl.actor_id == actor.id).distinct()
        )
    )
    found.update(
        session.scalars(
            select(ApiToken.issued_by_id).where(ApiToken.actor_id == actor.id).distinct()
        )
    )
    if actor.external_id and actor.external_id != BOOTSTRAP_EXTERNAL_ID:
        found.add(actor.external_id_set_by_id or ANY_ADMIN)
    return {c for c in found if c is not None and c != actor.id}


def _live_bootstrap_admin_id(session: Session) -> str | None:
    """The bootstrap admin's id while it, or anyone it minted a token for through no sign-in,
    holds such a token that still works, else None."""
    root = bootstrap_admin(session)
    return root.id if root is not None and bootstrap_chain_is_live(session, root) else None


def controller_closure(session: Session, direct: Iterable[str | None]) -> set[str]:
    """Everyone who could use a credential whose direct controllers are ``direct``.

    Follows control recursively: whoever could act as a controller could have minted or linked
    the credential as them. An actor nobody else controls, such as the bootstrap admin that
    created every first admin, is a root of trust and counts only as a direct controller. The
    bootstrap admin stops being one while it, or anyone it minted a token for through no
    sign-in, holds such a live token: whoever holds the bootstrap token could act as every admin
    it set up, so it counts like any other controller until it is unset. Only it links sign-ins
    with those tokens, so a sign-in left once they are revoked names it as a direct controller.
    """
    live_root = _live_bootstrap_admin_id(session)
    found = {c for c in direct if c is not None}
    queue = list(found)
    while queue:
        current = queue.pop()
        actor = session.get(Actor, current) if current != ANY_ADMIN else None
        if actor is None:
            continue
        for c in _identity_controllers(session, actor):
            if c in found:
                continue
            upstream = session.get(Actor, c) if c != ANY_ADMIN else None
            if (
                upstream is not None
                and upstream.id != live_root
                and not _identity_controllers(session, upstream)
            ):
                continue  # the root of trust, reached through an admin it set up
            found.add(c)
            queue.append(c)
    return found


def _any_admin(session: Session, ids: set[str]) -> bool:
    return any(
        (a := session.get(Actor, i)) is not None and a.is_admin for i in ids if i != ANY_ADMIN
    )


def _overlap(session: Session, a: set[str], b: set[str]) -> bool:
    """Whether one person could be in both sets; ANY_ADMIN stands for every admin."""
    if (a & b) - {ANY_ADMIN}:
        return True
    if ANY_ADMIN in a and (ANY_ADMIN in b or _any_admin(session, b)):
        return True
    return ANY_ADMIN in b and _any_admin(session, a)


def _add_controller(req: AccessRequest, controlled_by: str | None) -> None:
    known = req.credential_controller_ids
    controllers = list(known) if known is not None else [ANY_ADMIN]  # None: made before recording
    if controlled_by is not None and controlled_by not in controllers:
        controllers.append(controlled_by)
    req.credential_controller_ids = controllers


def submit(
    session: Session,
    actor: Actor,
    body: RequestCreate,
    policy: PolicyEngine,
    settings: Settings,
    proposer: Proposer | None = None,
    controlled_by: str | None = None,
) -> AccessRequest:
    """``controlled_by`` is ``credential_controller`` of the credential used to submit."""
    on_behalf_of_id = body.on_behalf_of_id
    if actor.kind is ActorKind.AGENT:
        if on_behalf_of_id not in (None, actor.owner_id):
            raise ForbiddenError("agents may only act on behalf of their owner")
        on_behalf_of_id = actor.owner_id
    elif on_behalf_of_id is not None:
        raise InvalidInputError("only agents may set on_behalf_of_id")

    if body.scope is not None:
        _check_scope(body.scope, settings)
    if body.system_id is not None:
        _get_system(session, body.system_id)
    intake = None
    if body.scope is None and body.text and proposer is not None:
        intake = _propose(session, proposer, body.text, body.system_id, settings)

    req = AccessRequest(
        requester_id=actor.id,
        on_behalf_of_id=on_behalf_of_id,
        raw_text=body.text,
        justification=body.justification,
        system_id=body.system_id,
        status=S.SUBMITTED,
        credential_controller_ids=[],
    )
    _add_controller(req, controlled_by)
    session.add(req)
    session.flush()
    decision = None
    if body.scope is not None and body.system_id is not None:
        decision = _evaluate_scope(session, req, body.system_id, body.scope, policy, "requester")
    elif isinstance(intake, Proposal):
        decision = _evaluate_scope(session, req, intake.system_id, intake.scope, policy, "ai")
    evidence.record(
        session,
        "request.submitted",
        request_id=req.id,
        actor_id=actor.id,
        payload={
            "raw_text": body.text,
            "justification": body.justification,
            "system_id": body.system_id,
            "on_behalf_of_id": on_behalf_of_id,
            "credential_controller_id": controlled_by,
        },
    )
    proposal_id = _record_intake(session, req, intake) if intake is not None else None
    if decision is not None and proposal_id is not None:
        _record_scope(session, req, None, *decision, source="ai", proposal_id=proposal_id)
    elif decision is not None:
        _record_scope(session, req, actor.id, *decision, source="requester")
    return req


def _propose(
    session: Session, proposer: Proposer, text: str, system_id: str | None, settings: Settings
) -> Outcome:
    stmt = select(System).order_by(System.name)
    if system_id is not None:
        stmt = stmt.where(System.id == system_id)
    candidates = [Candidate(s.id, s.name, s.kind, s.environment) for s in session.scalars(stmt)]
    if not candidates:
        return NoProposal("no systems registered", proposer.model)
    # Nothing is written yet; end the transaction so a slow model holds no locks (SQLite's
    # BEGIN IMMEDIATE would block every other request until the model replies).
    session.rollback()
    outcome = proposer.propose(text, candidates)
    if not isinstance(outcome, Proposal):
        return outcome
    if outcome.system_id not in {c.id for c in candidates}:
        return NoProposal("proposal named an unknown system", outcome.model)
    try:
        _check_scope(outcome.scope, settings)
    except InvalidInputError as exc:
        return NoProposal(exc.detail, outcome.model)
    return outcome


def _record_intake(session: Session, req: AccessRequest, intake: Outcome) -> str | None:
    if isinstance(intake, NoProposal):
        evidence.record(
            session,
            "ai.unscoped",
            request_id=req.id,
            payload={"model": intake.model, "reason": intake.reason},
        )
        return None
    proposal = AIProposal(
        request_id=req.id,
        model=intake.model,
        system_id=intake.system_id,
        proposed_scope=intake.scope.model_dump(),
        rationale=intake.rationale,
    )
    session.add(proposal)
    session.flush()
    evidence.record(
        session,
        "ai.proposed",
        request_id=req.id,
        payload={
            "proposal_id": proposal.id,
            "model": proposal.model,
            "system_id": proposal.system_id,
            "scope": proposal.proposed_scope,
            "rationale": proposal.rationale,
        },
    )
    return proposal.id


def set_scope(
    session: Session,
    actor: Actor,
    req: AccessRequest,
    system_id: str,
    scope: Scope,
    policy: PolicyEngine,
    settings: Settings,
    controlled_by: str | None = None,
) -> AccessRequest:
    if actor.id != req.requester_id:
        raise ForbiddenError("only the requester can set the scope")
    _check_scope(scope, settings)
    _get_system(session, system_id)
    decision = _evaluate_scope(session, req, system_id, scope, policy, "requester")
    _add_controller(req, controlled_by)
    _record_scope(
        session,
        req,
        actor.id,
        *decision,
        source="requester",
        credential_controller_id=controlled_by,
    )
    return req


def _evaluate_scope(
    session: Session,
    req: AccessRequest,
    system_id: str,
    scope: Scope,
    policy: PolicyEngine,
    source: str,
) -> tuple[dict[str, Any], PolicyResult]:
    # Ask the policy engine before any evidence write: its latency must not hold the evidence lock.
    req.system_id = system_id
    req.scope = scope.model_dump()
    pin = policy_input(session, req, source)
    return pin, policy.evaluate(pin)


def _record_scope(
    session: Session,
    req: AccessRequest,
    actor_id: str | None,
    pin: dict[str, Any],
    result: PolicyResult,
    **extra: Any,
) -> None:
    transition(session, req, S.SCOPED, actor_id, system_id=req.system_id, scope=req.scope, **extra)
    _record_decision(session, req, pin, result)


def policy_input(session: Session, req: AccessRequest, scope_source: str) -> dict[str, Any]:
    system = session.get(System, req.system_id) if req.system_id else None
    requester = session.get(Actor, req.requester_id)
    on_behalf_of = session.get(Actor, req.on_behalf_of_id) if req.on_behalf_of_id else None

    def actor_view(a: Actor | None) -> dict[str, Any] | None:
        if a is None:
            return None
        return {"id": a.id, "kind": a.kind.value, "name": a.name, "owner_id": a.owner_id}

    return {
        "request": {"id": req.id, "scope": req.scope, "scope_source": scope_source},
        "requester": actor_view(requester),
        "on_behalf_of": actor_view(on_behalf_of),
        "system": (
            {"id": system.id, "name": system.name, "kind": system.kind, "env": system.environment}
            if system
            else None
        ),
    }


def _record_decision(
    session: Session, req: AccessRequest, pin: dict[str, Any], result: PolicyResult
) -> None:
    session.add(
        PolicyDecision(
            request_id=req.id,
            outcome=result.outcome,
            reasons=result.reasons,
            engine=result.engine,
            policy_version=result.version,
            input=pin,
        )
    )
    evidence.record(
        session,
        "policy.decided",
        request_id=req.id,
        payload={
            "outcome": result.outcome.value,
            "reasons": result.reasons,
            "engine": result.engine,
            "policy_version": result.version,
            "input": pin,
        },
    )
    if result.outcome is DecisionOutcome.ALLOW:
        _grant(session, req, None, reason="policy auto-approved")
    elif result.outcome is DecisionOutcome.REQUIRE_APPROVAL:
        transition(session, req, S.PENDING_APPROVAL, None)
    else:
        transition(session, req, S.DENIED, None, reason="policy denied")


def _grant(session: Session, req: AccessRequest, actor_id: str | None, reason: str) -> None:
    assert req.scope is not None  # noqa: S101 - scoped before any grant
    req.expires_at = utcnow() + timedelta(seconds=int(req.scope["duration_seconds"]))
    transition(
        session, req, S.APPROVED, actor_id, reason=reason, expires_at=req.expires_at.isoformat()
    )


def approve(
    session: Session,
    approver: Actor,
    req: AccessRequest,
    verdict: ApprovalVerdict,
    comment: str | None,
    via: str = "api",
    controlled_by: str | None = None,
) -> AccessRequest:
    """Record a human's verdict. ``controlled_by`` is ``credential_controller`` of the
    approver's credential: who minted their API token or linked their sign-in."""
    if req.status is not S.PENDING_APPROVAL:
        raise ConflictError(f"request is {req.status}, not pending_approval")
    if approver.kind is not ActorKind.HUMAN:
        raise ForbiddenError("only humans can approve requests")
    # The root of trust can act as every admin it created, so control isn't traced to it.
    root = bootstrap_admin(session)
    if root is not None and root.id == approver.id:
        raise ForbiddenError(
            "the bootstrap admin can't approve requests; approve as an admin you created"
        )
    requester = session.get(Actor, req.requester_id)
    involved = {req.requester_id, req.on_behalf_of_id, requester.owner_id if requester else None}
    if root is not None and root.id in involved and verdict is ApprovalVerdict.APPROVE:
        raise ForbiddenError(
            "segregation of duties: requests the bootstrap admin makes, or its agents make, can't "
            "be approved, since it can act as every admin it set up; make the request as an "
            "admin you created"
        )
    if approver.id in involved:
        raise ForbiddenError("segregation of duties: you cannot approve your own request")
    # None: made before controllers were recorded, so assume any admin could have made it.
    controllers = req.credential_controller_ids
    request_side = controller_closure(
        session, controllers if controllers is not None else [ANY_ADMIN]
    )
    if _overlap(session, request_side, {approver.id}):
        raise ForbiddenError(
            "segregation of duties: you issued the token or linked the sign-in this request "
            "was made with, or created or set up an admin who did (or it was linked before "
            "Weirkey recorded who linked it)"
        )
    request_side |= {i for i in involved if i is not None}
    # A token you minted or a sign-in you linked yourself: whoever could act as you could have.
    direct = (
        _identity_controllers(session, approver)
        if controlled_by == approver.id
        else {controlled_by}
    )
    approver_side = controller_closure(session, direct) - {approver.id}
    if _overlap(session, request_side, approver_side):
        raise ForbiddenError(
            "segregation of duties: someone who could have made this request also issued your "
            "token or linked your sign-in, directly or through an admin they set up; ask another "
            "admin, one this request doesn't involve and who didn't set up its credentials, to "
            "issue your token or link your sign-in"
        )
    if not (approver.is_approver or approver.is_admin):
        raise ForbiddenError("only approvers can approve requests; an admin can make you one")

    session.add(
        Approval(
            request_id=req.id,
            approver_id=approver.id,
            verdict=verdict,
            comment=comment,
            credential_controller_ids=[controlled_by] if controlled_by is not None else [],
        )
    )
    evidence.record(
        session,
        "approval.recorded",
        request_id=req.id,
        actor_id=approver.id,
        payload={"verdict": verdict.value, "comment": comment, "via": via},
    )
    if verdict is ApprovalVerdict.APPROVE:
        _grant(session, req, approver.id, reason="human approved")
    else:
        transition(session, req, S.DENIED, approver.id, reason="human denied")
    return req


def check_can_cancel(actor: Actor, req: AccessRequest) -> None:
    if not (actor.is_admin or actor.id in (req.requester_id, req.on_behalf_of_id)):
        raise ForbiddenError("only the requester or an admin can cancel")


def cancel(session: Session, actor: Actor, req: AccessRequest) -> AccessRequest:
    check_can_cancel(actor, req)
    if req.status is S.EXECUTING:
        raise ConflictError("live credentials must be revoked; use execution.cancel")
    transition(session, req, S.CANCELLED, actor.id)
    return req
