import json
import unicodedata
from datetime import datetime
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from weirkey_server.models import ActorKind, ApprovalVerdict, DecisionOutcome, RequestStatus

MAX_SCOPE_RESOURCES = 50
MAX_SCOPE_PARAMS_BYTES = 4096
# Control, format (e.g. bidi overrides), surrogate and line/paragraph separator characters.
HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def is_hidden(char: str) -> bool:
    """True for characters that break lines or change how surrounding text displays."""
    return unicodedata.category(char) in HIDDEN_CATEGORIES


def _printable(value: str) -> str:
    if bad := next((c for c in value if is_hidden(c)), None):
        raise ValueError(f"must not contain control or line-break characters (found {bad!r})")
    return value


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ActorCreate(BaseModel):
    kind: ActorKind
    name: str = Field(min_length=1, max_length=200)
    external_id: str | None = Field(default=None, max_length=500)
    owner_id: str | None = None
    is_admin: bool = False
    is_approver: bool = False
    token_expires_in_days: int | None = Field(
        default=None, ge=1, description="Lifetime of the first token; defaults to the server's."
    )
    token_sha256: str | None = Field(
        default=None,
        pattern="^[0-9a-f]{64}$",
        description=(
            "Enroll a token the human made themselves (`weirkey token new`) by its SHA-256, "
            "instead of minting one; needs WEIRKEY_ALLOW_ENROLLED_TOKENS=true."
        ),
    )

    @model_validator(mode="after")
    def _agents_have_owners(self) -> "ActorCreate":
        if self.kind is ActorKind.AGENT and self.owner_id is None:
            raise ValueError("agents must have an owner_id")
        if self.kind is ActorKind.AGENT and self.is_admin:
            raise ValueError("agents cannot be admins")
        if self.kind is ActorKind.AGENT and self.is_approver:
            raise ValueError("agents cannot be approvers")
        return self


class ActorUpdate(BaseModel):
    """Fields an admin may change. Omitted fields are left as they are."""

    external_id: str | None = Field(default=None, max_length=500)
    # Optional, but never null: omit a flag to leave it unchanged.
    is_approver: bool | SkipJsonSchema[None] = None
    disabled: bool | SkipJsonSchema[None] = None

    @field_validator("is_approver", "disabled")
    @classmethod
    def _not_null(cls, value: bool | None) -> bool:
        if value is None:
            raise ValueError("must be true or false")
        return value


class ActorOut(_Out):
    id: str
    kind: ActorKind
    name: str
    external_id: str | None
    owner_id: str | None
    is_admin: bool
    is_approver: bool
    disabled: bool
    created_at: datetime


class TokenCreate(BaseModel):
    expires_in_days: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Defaults to WEIRKEY_DEFAULT_TOKEN_TTL_DAYS; at most WEIRKEY_MAX_TOKEN_TTL_DAYS."
        ),
    )


class TokenOut(BaseModel):
    token: str
    expires_at: datetime | None


class TokenInfo(_Out):
    """An API token's metadata; the token itself is never shown again."""

    id: str
    actor_id: str
    issued_by_id: str | None
    # The sign-in it was minted through; relinking or unlinking that sign-in revokes it.
    issued_via_external_id: str | None
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked: bool


class OidcConfigOut(BaseModel):
    issuer: str
    client_id: str
    user_claim: str


class AuthConfigOut(BaseModel):
    oidc: OidcConfigOut | None


class RevokedOut(BaseModel):
    revoked: int


class ActorWithToken(ActorOut):
    token: str | None = Field(description="None when the token was enrolled by its hash.")
    token_expires_at: datetime | None


class SystemCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: str = Field(min_length=1, max_length=64, examples=["kubernetes", "terraform"])
    environment: str = Field(min_length=1, max_length=64, examples=["staging", "production"])
    config: dict[str, Any] = Field(default_factory=dict)


class SystemOut(_Out):
    id: str
    name: str
    kind: str
    environment: str
    config: dict[str, Any]
    created_at: datetime


class ConnectorOut(_Out):
    name: str = Field(examples=["kubernetes"])
    runners: list[str] | None = Field(
        default=None, description="The Terraform runners enabled; null for other connectors"
    )
    package: str | None = Field(default=None, description="The package of a plugin connector")
    version: str | None = None


class Scope(BaseModel):
    """A precise, least-privilege description of what is being asked for."""

    action: str = Field(
        pattern=r"^[a-z0-9_]+(\.[a-z0-9_]+)+$", examples=["kubernetes.rollout_restart"]
    )
    resources: list[
        Annotated[str, StringConstraints(min_length=1, max_length=253), AfterValidator(_printable)]
    ] = Field(min_length=1, max_length=MAX_SCOPE_RESOURCES, examples=[["deployment/payments"]])
    duration_seconds: int = Field(gt=0)
    # Identifier-like (e.g. replicas, app/tier), so a name can't make one parameter look like
    # part of another.
    params: dict[
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_./-]{0,63}$")], Any
    ] = Field(default_factory=dict, json_schema_extra={"additionalProperties": False})

    @field_validator("params")
    @classmethod
    def _params_small(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, default=str)) > MAX_SCOPE_PARAMS_BYTES:
            raise ValueError(f"params must be at most {MAX_SCOPE_PARAMS_BYTES} bytes of JSON")
        return value


class RequestCreate(BaseModel):
    text: str | None = Field(default=None, max_length=4000)
    justification: str | None = Field(default=None, max_length=4000)
    system_id: str | None = None
    scope: Scope | None = None
    on_behalf_of_id: str | None = None

    @model_validator(mode="after")
    def _text_or_scope(self) -> "RequestCreate":
        if not self.text and self.scope is None:
            raise ValueError("provide text, scope, or both")
        if self.scope is not None and self.system_id is None:
            raise ValueError("system_id is required when scope is given")
        return self


class ScopeUpdate(BaseModel):
    system_id: str
    scope: Scope


class ApprovalCreate(BaseModel):
    verdict: ApprovalVerdict
    comment: str | None = Field(default=None, max_length=4000)


class AIProposalOut(_Out):
    id: str
    model: str
    system_id: str | None
    proposed_scope: dict[str, Any]
    rationale: str | None
    created_at: datetime


class PolicyDecisionOut(_Out):
    id: str
    outcome: DecisionOutcome
    reasons: list[str]
    engine: str
    policy_version: str | None
    created_at: datetime


class ApprovalOut(_Out):
    id: str
    approver_id: str
    verdict: ApprovalVerdict
    comment: str | None
    created_at: datetime


class RequestOut(_Out):
    id: str
    requester_id: str
    on_behalf_of_id: str | None
    raw_text: str | None
    justification: str | None
    system_id: str | None
    scope: dict[str, Any] | None
    status: RequestStatus
    expires_at: datetime | None
    execution: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime
    proposals: list[AIProposalOut]
    decisions: list[PolicyDecisionOut]
    approvals: list[ApprovalOut]


class CredentialOut(BaseModel):
    request: RequestOut
    kind: str = Field(examples=["kubeconfig"])
    expires_at: datetime
    kubeconfig: str = Field(description="Shown once; Weirkey does not store it.")
    resources: list[str] = Field(
        default_factory=list,
        description="What the credential can reach. A deployment's pods are named when issued.",
        examples=[["pod/payments-7d9f8-abcde"]],
    )


class EvidenceOut(_Out):
    seq: int
    event_type: str
    request_id: str | None
    actor_id: str | None
    payload: dict[str, Any]
    prev_hash: str
    hash: str
    created_at: datetime


class VerifyOut(BaseModel):
    valid: bool
    events_checked: int
    first_invalid_seq: int | None
    error: str | None
    keyed: bool


Commit = Annotated[str, StringConstraints(max_length=64)]


class RunClaim(BaseModel):
    """Which run a pipeline step serves: its ID (CI), or the Atlantis project it runs in.

    Either way the step's branch must be the one Weirkey ran the pipeline on.
    """

    run_id: str | None = Field(default=None, max_length=36)
    runner: str | None = Field(default=None, max_length=32)
    repository: str | None = Field(default=None, max_length=200)
    project: str | None = Field(default=None, max_length=200)
    branch: str | None = Field(default=None, max_length=255)
    workspace: str | None = Field(default=None, max_length=200)
    head_repository: str | None = Field(default=None, max_length=200)
    pull_num: str | None = Field(default=None, max_length=20)
    commit: Commit | None = None
    run_key: str | None = Field(
        default=None,
        max_length=100,
        description="The key Weirkey started the pipeline with, which claims the run once, or "
        "the run key the claim gave.",
    )
    apply_ticket: str | None = Field(
        default=None,
        max_length=100,
        description="The apply ticket an accepted plan gave, which claims the run again once "
        "(Atlantis's apply phase plans again).",
    )


class PlannedResourceChange(BaseModel):
    actions: list[str] = Field(max_length=10)
    importing: dict[str, Any] | None = None


class PlannedResource(BaseModel):
    address: str = Field(max_length=1000)
    previous_address: str | None = Field(default=None, max_length=1000)
    change: PlannedResourceChange


RunKey = Annotated[str | None, Field(max_length=100, description="The run key; required.")]
PlanDigest = Annotated[
    str, Field(pattern=r"^[0-9a-f]{64}$", description="SHA-256 of the saved plan file, in hex.")
]


class PlanReport(BaseModel):
    """`resource_changes` from `terraform show -json`, without values."""

    run_key: RunKey = None
    commit: Commit | None = None
    url: str | None = Field(default=None, max_length=500, description="The pipeline job's URL.")
    resource_changes: list[PlannedResource] = Field(default_factory=list, max_length=10000)
    plan_digest: PlanDigest | None = None


class StepReport(BaseModel):
    run_key: RunKey = None
    commit: Commit | None = None


class ApplyStart(BaseModel):
    """The apply ticket the accepted plan gave, and the digest of the plan about to be applied."""

    apply_ticket: str = Field(max_length=100)
    plan_digest: PlanDigest
    commit: Commit | None = None


class StepResult(StepReport):
    ok: bool
    detail: str | None = Field(default=None, max_length=2000)
    apply_token: str | None = Field(default=None, max_length=100)


class RunOut(_Out):
    id: str
    action: str
    targets: list[str]
    state: str
    changes: list[dict[str, Any]] | None
    detail: str | None
    expires_at: datetime


class ClaimedRun(RunOut):
    """The run this step serves. `run_key` is set for the step that claimed it first, or with an
    apply ticket: send it with this step's plan and failure reports. The key a CI pipeline was
    started with, and the ticket, work no more."""

    run_key: str | None = None


class PlanVerdict(RunOut):
    """Whether the step may apply the plan. If so, `apply_ticket` starts that apply once, for
    this plan file only; the run key works no more."""

    apply: bool
    apply_ticket: str | None = None


class ApplyStarted(RunOut):
    """The apply may start; report its outcome with `apply_token`."""

    apply_token: str
