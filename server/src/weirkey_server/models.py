import enum
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Boolean, Enum, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from weirkey_server.db import Base, UTCDateTime


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return str(uuid.uuid4())


def _enum(cls: type[enum.Enum]) -> Enum:
    return Enum(cls, native_enum=False, length=32, values_callable=lambda e: [m.value for m in e])


class ActorKind(enum.StrEnum):
    HUMAN = "human"
    AGENT = "agent"


class RequestStatus(enum.StrEnum):
    SUBMITTED = "submitted"
    SCOPED = "scoped"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    DENIED = "denied"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class DecisionOutcome(enum.StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class ApprovalVerdict(enum.StrEnum):
    APPROVE = "approve"
    DENY = "deny"


class Actor(Base):
    """A person or an agent. Agents may be owned by a human or run as org-owned services."""

    __tablename__ = "actors"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    kind: Mapped[ActorKind] = mapped_column(_enum(ActorKind))
    name: Mapped[str] = mapped_column(String(200))
    external_id: Mapped[str | None] = mapped_column(String(500), unique=True)
    # The admin who last set external_id: they control which Slack/OIDC/Backstage login acts as it.
    external_id_set_by_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"))
    owner_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"))
    # The admin who created it and was shown its first token; None for the bootstrap admin.
    created_by_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_approver: Mapped[bool] = mapped_column(Boolean, default=False)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class ActorControl(Base):
    """Append-only: everyone who ever gained control of an actor, kept after relinks."""

    __tablename__ = "actor_control_history"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    actor_id: Mapped[str] = mapped_column(ForeignKey("actors.id"), index=True)
    # None: linked before Weirkey recorded who, so any admin could have done it.
    controller_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"))
    via: Mapped[str] = mapped_column(String(20))  # "created", "token" or "external_id"
    external_id: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    actor_id: Mapped[str] = mapped_column(ForeignKey("actors.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Who minted it; None for the bootstrap token from the environment.
    issued_by_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    # None: never expires (the bootstrap token, and tokens made before tokens expired).
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # The sign-in (external_id) it was minted through, directly or with a token that was.
    issued_via_external_id: Mapped[str | None] = mapped_column(String(500), index=True)
    # The admin who registered its hash: its holder made the token, so that admin never saw it.
    enrolled_by_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"))

    actor: Mapped[Actor] = relationship(foreign_keys=[actor_id])


class System(Base):
    """A target that actions run against, e.g. a Kubernetes cluster or Terraform workspace."""

    __tablename__ = "systems"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    kind: Mapped[str] = mapped_column(String(64))
    environment: Mapped[str] = mapped_column(String(64))
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class AccessRequest(Base):
    __tablename__ = "requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    requester_id: Mapped[str] = mapped_column(ForeignKey("actors.id"), index=True)
    on_behalf_of_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"))
    raw_text: Mapped[str | None] = mapped_column(Text)
    justification: Mapped[str | None] = mapped_column(Text)
    system_id: Mapped[str | None] = mapped_column(ForeignKey("systems.id"))
    scope: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    status: Mapped[RequestStatus] = mapped_column(_enum(RequestStatus), index=True)
    # Who minted the tokens (or linked the sign-ins) used to submit and scope it.
    credential_controller_ids: Mapped[list[str] | None] = mapped_column(JSON, default=list)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # What the executor created for this request (never the secret), so it can be revoked.
    execution: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)

    requester: Mapped[Actor] = relationship(foreign_keys=[requester_id])
    on_behalf_of: Mapped[Actor | None] = relationship(foreign_keys=[on_behalf_of_id])
    system: Mapped[System | None] = relationship()
    proposals: Mapped[list["AIProposal"]] = relationship(order_by="AIProposal.created_at")
    decisions: Mapped[list["PolicyDecision"]] = relationship(order_by="PolicyDecision.created_at")
    approvals: Mapped[list["Approval"]] = relationship(order_by="Approval.created_at")


class AIProposal(Base):
    """What the AI suggested. Stored apart from decisions so audits can tell them apart."""

    __tablename__ = "ai_proposals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), index=True)
    model: Mapped[str] = mapped_column(String(200))
    system_id: Mapped[str | None] = mapped_column(ForeignKey("systems.id"))
    proposed_scope: Mapped[dict[str, Any]] = mapped_column(JSON)
    rationale: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class PolicyDecision(Base):
    __tablename__ = "policy_decisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), index=True)
    outcome: Mapped[DecisionOutcome] = mapped_column(_enum(DecisionOutcome))
    reasons: Mapped[list[str]] = mapped_column(JSON, default=list)
    engine: Mapped[str] = mapped_column(String(100))
    policy_version: Mapped[str | None] = mapped_column(String(200))
    input: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), index=True)
    approver_id: Mapped[str] = mapped_column(ForeignKey("actors.id"))
    verdict: Mapped[ApprovalVerdict] = mapped_column(_enum(ApprovalVerdict))
    comment: Mapped[str | None] = mapped_column(Text)
    # Who minted the token (or linked the sign-in) the approver used; None: made before recording.
    credential_controller_ids: Mapped[list[str] | None] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class EvidenceEvent(Base):
    """Append-only, hash-chained audit record. Each hash covers the previous one."""

    __tablename__ = "evidence_events"

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    event_type: Mapped[str] = mapped_column(String(100), index=True)
    request_id: Mapped[str | None] = mapped_column(ForeignKey("requests.id"), index=True)
    actor_id: Mapped[str | None] = mapped_column(ForeignKey("actors.id"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class EvidenceChainHead(Base):
    """Single-row table locked on append so concurrent writers serialize.

    `mac` authenticates `seq` and `hash` with the evidence key, so the tail can't be cut off.
    """

    __tablename__ = "evidence_chain_head"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seq: Mapped[int] = mapped_column(Integer)
    hash: Mapped[str] = mapped_column(String(64))
    mac: Mapped[str | None] = mapped_column(String(64))


class TerraformRun(Base):
    """A run handed to a pipeline (Atlantis, CI) whose Weirkey step reports its plan here.

    `lock_key` is held while the run is open, so one pipeline project serves one request at a
    time; `key_hash` binds it to the one pipeline step that holds its run key, minted when
    the step claimed it (`claimed_at`), `commit` to the commit its first plan came from, and
    `apply_token_hash` its outcome to the step that started its apply. Once a plan that may
    apply is accepted, the key works no more: `ticket_hash` is a one-time apply ticket for the
    plan whose digest is `plan_digest`, usable on Atlantis only once Weirkey asked Atlantis to
    apply (`apply_opened`).
    """

    __tablename__ = "terraform_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), index=True)
    runner: Mapped[str] = mapped_column(String(32))
    lock_key: Mapped[str | None] = mapped_column(String(500), unique=True)
    action: Mapped[str] = mapped_column(String(32))
    targets: Mapped[list[str]] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(16))
    ref: Mapped[str | None] = mapped_column(String(255))
    workspace: Mapped[str | None] = mapped_column(String(200))
    commit: Mapped[str | None] = mapped_column(String(64))
    key_hash: Mapped[str | None] = mapped_column(String(64))
    claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    apply_token_hash: Mapped[str | None] = mapped_column(String(64))
    ticket_hash: Mapped[str | None] = mapped_column(String(64))
    plan_digest: Mapped[str | None] = mapped_column(String(64))
    apply_opened: Mapped[bool] = mapped_column(Boolean, default=False)
    changes: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    detail: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class FluxApproval(Base):
    """A plan Weirkey approved on a Tofu Controller `Terraform` object, until it withdraws it.

    Written before the approval and deleted once it's withdrawn, so an approval a stopped pod
    left on the object is found and withdrawn after a restart. `seen_at` is moved on while a
    run watches the apply; a row it stopped moving is left over.
    """

    __tablename__ = "flux_approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), index=True)
    namespace: Mapped[str] = mapped_column(String(63))
    terraform: Mapped[str] = mapped_column(String(253))
    in_cluster: Mapped[bool] = mapped_column(Boolean, default=False)
    context: Mapped[str | None] = mapped_column(String(253))
    plan: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)
