"""Callbacks for the Weirkey step in an Atlantis workflow or CI pipeline."""

import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from weirkey_server.api.deps import SessionDep, SettingsDep
from weirkey_server.models import TerraformRun
from weirkey_server.schemas import (
    ApplyStart,
    ApplyStarted,
    ClaimedRun,
    PlanReport,
    PlanVerdict,
    RunClaim,
    RunOut,
    StepResult,
)
from weirkey_server.terraform import pipeline

router = APIRouter(prefix="/v1/terraform/runs", tags=["terraform"])
_bearer = HTTPBearer(auto_error=False)


def runner_token(
    settings: SettingsDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> frozenset[str]:
    """Which runs the caller's token serves: CI pipelines' (WEIRKEY_RUNNER_TOKEN), Atlantis's
    (WEIRKEY_ATLANTIS_RUNNER_TOKEN), or both if they're the same."""
    tokens = {pipeline.CI: settings.runner_token, pipeline.ATLANTIS: settings.atlantis_runner_token}
    if not any(tokens.values()):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "pipeline runs are off here")
    given = (creds.credentials if creds else "").encode()
    kinds = frozenset(
        k
        for k, expected in tokens.items()
        if expected is not None and hmac.compare_digest(given, expected.get_secret_value().encode())
    )
    if not kinds:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "missing or invalid runner token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return kinds


Runner = Annotated[frozenset[str], Depends(runner_token)]


@router.post("/claim", response_model=ClaimedRun)
def claim(body: RunClaim, kinds: Runner, session: SessionDep) -> dict[str, Any]:
    run, run_key = pipeline.claim(session, kinds=kinds, **body.model_dump())
    return {**RunOut.model_validate(run).model_dump(), "run_key": run_key}


@router.post("/{run_id}/plan", response_model=PlanVerdict)
def report_plan(
    run_id: str, body: PlanReport, kinds: Runner, session: SessionDep
) -> dict[str, Any]:
    plan = body.model_dump(exclude_none=True, exclude={"run_key", "plan_digest"})
    run, ticket = pipeline.submit_plan(
        session, run_id, kinds, body.run_key, body.commit, plan, body.url, body.plan_digest
    )
    out = RunOut.model_validate(run).model_dump()
    return {**out, "apply": ticket is not None, "apply_ticket": ticket}


@router.post("/{run_id}/apply", response_model=ApplyStarted)
def start_apply(
    run_id: str, body: ApplyStart, kinds: Runner, session: SessionDep
) -> dict[str, Any]:
    run, token = pipeline.start_apply(
        session, run_id, kinds, body.apply_ticket, body.plan_digest, body.commit
    )
    return {**RunOut.model_validate(run).model_dump(), "apply_token": token}


@router.post("/{run_id}/result", response_model=RunOut)
def report_result(
    run_id: str, body: StepResult, kinds: Runner, session: SessionDep
) -> TerraformRun:
    return pipeline.finish(
        session, run_id, kinds, body.run_key, body.commit, body.ok, body.detail, body.apply_token
    )
