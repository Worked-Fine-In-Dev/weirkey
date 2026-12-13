"""Runs carried out by a pipeline (Atlantis, CI) whose Weirkey step checks in with Weirkey.

A pipeline can't be asked for its plan, so the Weirkey step inside it reports the plan here.
`weirkey terraform plan` claims the open run, plans only its approved addresses and sends the
planned changes; Weirkey checks them and answers whether the step may apply.
`weirkey terraform apply` applies that saved plan only if Weirkey still allows it, then
reports how it went. Steps authenticate with WEIRKEY_RUNNER_TOKEN, which can do nothing else.

A run moves dispatched -> planned -> applying -> applied, or ends refused, failed or closed
(Weirkey stopped waiting before the apply started). Its `lock_key` is held while it is open,
so one pipeline project serves one request at a time.
"""

import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from weirkey_server import evidence
from weirkey_server.errors import ConflictError, ExecutorError, NotFoundError
from weirkey_server.execution import RUN_GRACE, Grant
from weirkey_server.lifecycle import _as_utc
from weirkey_server.models import AccessRequest, RequestStatus, TerraformRun, utcnow
from weirkey_server.terraform import changes, check

OPEN = {"dispatched", "planned", "applying"}


def lock_key(runner: str, *parts: str) -> str:
    return ":".join([runner, *parts])


def snapshot(run: TerraformRun) -> dict[str, Any]:
    return {"state": run.state, "changes": run.changes, "detail": run.detail}


class Runs:
    """Weirkey's side of the runs: open one for a request, read it, close it."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        poll: float = 5.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._factory = session_factory
        self._poll = poll
        self._sleep = sleep

    def open(self, grant: Grant, plan: dict[str, Any], runner: str, key: str, ref: str) -> str:
        with self._factory() as s:
            held = s.scalars(select(TerraformRun).where(TerraformRun.lock_key == key)).first()
            # A pipeline that died mid-run never reports; its lock lapses after the window. An
            # apply may still be running, so it stays open to record its outcome if it does.
            if held is not None and utcnow() >= _as_utc(held.expires_at) + RUN_GRACE:
                held.lock_key = None
                held.state = "closed" if held.state in ("dispatched", "planned") else held.state
                s.flush()
            elif held is not None:
                raise ExecutorError(f"another Weirkey request is running {key}; try again later")
            run = TerraformRun(
                request_id=grant.request_id,
                runner=runner,
                lock_key=key,
                action=plan["action"],
                targets=plan["targets"],
                state="dispatched",
                ref=ref,
                workspace=plan["workspace"],
                expires_at=grant.expires_at,
            )
            s.add(run)
            try:
                s.commit()
            except IntegrityError:
                raise ExecutorError(
                    f"another Weirkey request is running {key}; try again later"
                ) from None
            return run.id

    def get(self, run_id: str) -> dict[str, Any]:
        with self._factory() as s:
            return snapshot(_locked(s, run_id))

    def wait(
        self, run_id: str, until: datetime, done: Callable[[dict[str, Any]], bool]
    ) -> dict[str, Any]:
        """Poll the run until `done` says so or `until` passes; returns its last state."""
        while True:
            run = self.get(run_id)
            left = (until - utcnow()).total_seconds()
            if done(run) or left <= 0:
                return run
            self._sleep(min(self._poll, left))

    def close(self, run_id: str) -> dict[str, Any]:
        """Stop waiting: a run that hasn't started applying can no longer apply."""
        with self._factory() as s:
            run = _locked(s, run_id)
            if run.state in ("dispatched", "planned"):
                run.state = "closed"
            if run.state != "applying":
                run.lock_key = None
            s.commit()
            return snapshot(run)


# The pipeline's side, called through /v1/terraform/runs.


def claim(
    session: Session,
    *,
    run_id: str | None,
    runner: str | None,
    repository: str | None,
    project: str | None,
    branch: str | None,
    head_repository: str | None = None,
    workspace: str | None = None,
    pull_num: str | None = None,
    commit: str | None = None,
) -> TerraformRun:
    if run_id:
        run = session.get(TerraformRun, run_id)
        # Someone who starts the pipeline by hand with this run's ID, but another directory,
        # can't take the run over to apply the approved addresses there.
        if run is not None and run.workspace != workspace:
            run = None
    elif runner == "atlantis" and repository and project:
        # Only Atlantis runs are found by project; a CI run needs its ID and directory.
        key = lock_key(runner, repository, project)
        run = session.scalars(select(TerraformRun).where(TerraformRun.lock_key == key)).first()
        # A fork's branch of the same name can't take over the run either, nor can a pull
        # request's plan: only Atlantis's run for Weirkey's API call.
        fork = head_repository is not None and head_repository.lower() != repository.lower()
        if run is not None and (fork or not _api_run(run, pull_num, commit)):
            run = None
    else:
        raise NotFoundError("name the run, or the runner, repository and project")
    # Only the branch Weirkey asked for: a pull request's pipeline can't take over the run.
    if run is not None and run.ref != branch:
        run = None
    if run is None or run.state not in OPEN:
        raise NotFoundError("no open Weirkey run here; Weirkey runs this step itself")
    return run


def _api_run(run: TerraformRun, pull_num: str | None, commit: str | None) -> bool:
    """Whether Atlantis runs this step for Weirkey's API call, not for a pull request.

    Atlantis numbers an API run's pull request 0 and gives it the requested ref as its commit;
    newer versions use a negative number and the checked-out commit. A pull request from the
    approved branch has a positive number.
    """
    try:
        num = int(pull_num or "")
    except ValueError:
        return False
    return num < 0 or (num == 0 and commit == run.ref)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _locked(session: Session, run_id: str) -> TerraformRun:
    run = session.get(TerraformRun, run_id, with_for_update=True, populate_existing=True)
    if run is None:
        raise NotFoundError("no such run")
    return run


def _same_commit(run: TerraformRun, commit: str | None) -> None:
    if run.commit != commit:
        raise ConflictError(
            f"this run was planned from commit {run.commit}, not {commit}; nothing was applied"
        )


def _record(session: Session, run: TerraformRun, event: str, **payload: Any) -> None:
    evidence.record(
        session,
        f"terraform.run_{event}",
        request_id=run.request_id,
        payload={"run": run.id, "runner": run.runner, "commit": run.commit, **payload},
    )


def submit_plan(
    session: Session,
    run_id: str,
    commit: str | None,
    plan_json: dict[str, Any],
    url: str | None = None,
) -> tuple[TerraformRun, bool]:
    """Check a plan; returns the run and whether the step may apply it."""
    run = _locked(session, run_id)
    if run.state not in ("dispatched", "planned"):
        raise ConflictError(f"this run is {run.state}; it takes no more plans")
    if run.state == "dispatched":
        run.commit = commit
    _same_commit(run, commit)
    run.changes = found = changes(plan_json)
    try:
        check(found, run.targets, run.action)
        if run.action != "terraform.plan" and utcnow() >= _as_utc(run.expires_at):
            raise ExecutorError("the window ended before the plan was ready; nothing was applied")
    except ExecutorError as exc:
        run.state, run.detail, run.lock_key = "refused", exc.detail, None
        _record(session, run, "refused", changes=found, detail=exc.detail, url=url)
        session.commit()
        return run, False
    run.state = "planned"
    _record(session, run, "planned", changes=found, url=url)
    session.commit()
    return run, run.action != "terraform.plan"


def start_apply(session: Session, run_id: str, commit: str | None) -> tuple[TerraformRun, str]:
    """Start the apply; returns the run and the token its outcome must be reported with."""
    run = _locked(session, run_id)
    _same_commit(run, commit)
    if run.action == "terraform.plan":
        raise ConflictError("this request only allows a plan; nothing was applied")
    if run.state != "planned":
        raise ConflictError(f"this run is {run.state}, not planned; nothing was applied")
    req = session.get(AccessRequest, run.request_id)
    if req is None or req.status is not RequestStatus.EXECUTING:
        status = req.status.value if req else "gone"
        raise ConflictError(f"the request is {status}; nothing was applied")
    if utcnow() >= _as_utc(run.expires_at):
        raise ConflictError("the request's window has ended; nothing was applied")
    token = secrets.token_urlsafe(32)
    run.state, run.apply_token_hash = "applying", _token_hash(token)
    _record(session, run, "applying")
    session.commit()
    return run, token


def finish(
    session: Session,
    run_id: str,
    commit: str | None,
    ok: bool,
    detail: str | None,
    apply_token: str | None = None,
) -> TerraformRun:
    """The step's outcome: an apply that finished, or a plan or apply that failed."""
    run = _locked(session, run_id)
    if run.state != "dispatched":
        _same_commit(run, commit)
    # Only the step that started an apply can say how it ended.
    if run.state == "applying" and not hmac.compare_digest(
        _token_hash(apply_token or ""), run.apply_token_hash or ""
    ):
        raise ConflictError("only the step that started this apply can report its outcome")
    if run.state not in OPEN or (ok and run.state != "applying"):
        raise ConflictError(f"this run is {run.state}")
    run.state = "applied" if ok else "failed"
    run.detail, run.lock_key = detail, None
    _record(session, run, run.state, detail=detail)
    session.commit()
    return run
