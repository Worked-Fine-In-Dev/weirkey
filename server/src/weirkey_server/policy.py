from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field, ValidationError

from weirkey_server.errors import PolicyUnavailableError
from weirkey_server.models import DecisionOutcome


@dataclass(frozen=True)
class PolicyResult:
    outcome: DecisionOutcome
    reasons: list[str] = field(default_factory=list)
    engine: str = "unknown"
    version: str | None = None


class PolicyEngine(Protocol):
    def evaluate(self, policy_input: dict[str, Any]) -> PolicyResult: ...


class RequireApprovalPolicy:
    """Safe default until a real policy engine is configured: a human approves everything."""

    def evaluate(self, policy_input: dict[str, Any]) -> PolicyResult:
        return PolicyResult(
            outcome=DecisionOutcome.REQUIRE_APPROVAL,
            reasons=["default policy: every request needs human approval"],
            engine="builtin.require_approval",
            version="1",
        )


class _OPADecision(BaseModel):
    outcome: DecisionOutcome
    reasons: list[str] = Field(min_length=1)
    version: str = Field(min_length=1)


class OPAPolicy:
    """Asks an OPA server for a decision. Fails closed: no decision means no state change."""

    def __init__(
        self,
        url: str,
        decision_path: str = "weirkey/decision",
        timeout_seconds: float = 5.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.endpoint = f"{url.rstrip('/')}/v1/data/{decision_path.strip('/')}"
        self._client = client or httpx.Client(timeout=timeout_seconds)

    def evaluate(self, policy_input: dict[str, Any]) -> PolicyResult:
        try:
            resp = self._client.post(self.endpoint, json={"input": policy_input})
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PolicyUnavailableError("policy engine unavailable") from exc
        try:
            result = body.get("result") if isinstance(body, dict) else None
            decision = _OPADecision.model_validate(result)
        except ValidationError as exc:
            raise PolicyUnavailableError("policy engine returned no valid decision") from exc
        return PolicyResult(
            outcome=decision.outcome,
            reasons=decision.reasons,
            engine="opa",
            version=decision.version,
        )
