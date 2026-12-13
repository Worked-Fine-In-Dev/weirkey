"""Callbacks for the Weirkey step in an Atlantis workflow or CI pipeline."""

import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from weirkey_server.api.deps import SessionDep, SettingsDep
from weirkey_server.models import TerraformRun
from weirkey_server.schemas import (
    ApplyStarted,
    PlanReport,
    PlanVerdict,
    RunClaim,
    RunOut,
    StepReport,
    StepResult,
)
from weirkey_server.terraform import pipeline

router = APIRouter(prefix="/v1/terraform/runs", tags=["terraform"])
_bearer = HTTPBearer(auto_error=False)


def runner_token(
    settings: SettingsDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> None:
    expected = settings.runner_token
    if expected is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "pipeline runs are off here")
    given = creds.credentials if creds else ""
    if not hmac.compare_digest(given.encode(), expected.get_secret_value().encode()):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "missing or invalid runner token",
            headers={"WWW-Authenticate": "Bearer"},
        )


Runner = Annotated[None, Depends(runner_token)]


@router.post("/claim", response_model=RunOut)
def claim(body: RunClaim, _: Runner, session: SessionDep) -> TerraformRun:
    return pipeline.claim(session, **body.model_dump())


@router.post("/{run_id}/plan", response_model=PlanVerdict)
def report_plan(run_id: str, body: PlanReport, _: Runner, session: SessionDep) -> dict[str, Any]:
    plan = body.model_dump(exclude_none=True)
    run, apply = pipeline.submit_plan(session, run_id, body.commit, plan, body.url)
    return {**RunOut.model_validate(run).model_dump(), "apply": apply}


@router.post("/{run_id}/apply", response_model=ApplyStarted)
def start_apply(run_id: str, body: StepReport, _: Runner, session: SessionDep) -> dict[str, Any]:
    run, token = pipeline.start_apply(session, run_id, body.commit)
    return {**RunOut.model_validate(run).model_dump(), "apply_token": token}


@router.post("/{run_id}/result", response_model=RunOut)
def report_result(run_id: str, body: StepResult, _: Runner, session: SessionDep) -> TerraformRun:
    return pipeline.finish(session, run_id, body.commit, body.ok, body.detail, body.apply_token)
