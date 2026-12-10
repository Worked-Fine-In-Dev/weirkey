from dataclasses import dataclass, field
from typing import Any, Protocol

from weirkey.models import DecisionOutcome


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
