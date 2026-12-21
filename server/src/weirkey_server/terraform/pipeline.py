"""Runs carried out by a pipeline (Atlantis, CI) whose Weirkey step checks in with Weirkey.

A pipeline can't be asked for its plan, so the Weirkey step inside it reports the plan here.
`weirkey terraform plan` claims the open run, plans only its approved addresses and sends the
planned changes; Weirkey checks them and answers whether the step may apply.
`weirkey terraform apply` applies that saved plan only if Weirkey still allows it, then
reports how it went. Steps authenticate with WEIRKEY_RUNNER_TOKEN (CI) or
WEIRKEY_ATLANTIS_RUNNER_TOKEN (Atlantis), which can do nothing else, and with the run's key.

The runner token alone can't touch a run: every call also needs the run key, which only one
step holds, minted for the first step that claims the run. A CI system shows the pipeline's
parameters to whoever can see the build, so the key Weirkey starts a CI pipeline with only
claims the run, once; Atlantis's API can't pass one, so any first claim gets an Atlantis run's
key. A second claim without the minted key fails the run. Only the key's hash is stored.

Once Weirkey accepts a plan it may apply, the run key works no more: the step gets a one-time
apply ticket for that plan file, which is all it leaves on disk for its apply phase. The ticket
either starts the apply, for a plan file of the digest Weirkey checked, and the step gets the
apply token its outcome is reported with, or claims the run again for Atlantis's apply phase,
which plans again. On Atlantis it works only once Weirkey has asked Atlantis to apply: an early
one fails the run, since something else holds it. A wrong or used ticket is only refused, so a
step that knows a run's ID can't fail it.

A pull request's plan that runs Weirkey's step with the Atlantis runner token shows that the
Atlantis server holding the token also runs pull requests' code. Weirkey refuses it, fails the
repository's open Atlantis runs and records `terraform.shared_runner`.

A run moves dispatched -> planned -> applying -> applied, or ends refused, failed or closed
(Weirkey stopped waiting before the apply started). Its `lock_key` is held while it is open,
so one pipeline project serves one request at a time.
"""

import hashlib
import hmac
import logging
import secrets
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any, NoReturn

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from weirkey_server import evidence
from weirkey_server.errors import ConflictError, ExecutorError, ForbiddenError, NotFoundError
from weirkey_server.execution import RUN_GRACE, Grant
from weirkey_server.lifecycle import _as_utc
from weirkey_server.models import AccessRequest, RequestStatus, TerraformRun, utcnow
from weirkey_server.terraform import changes, check

OPEN = {"dispatched", "planned", "applying"}
CI, ATLANTIS = "ci", "atlantis"
SHARED = (
    "a pull request's plan ran Weirkey's step with the Atlantis runner token, so this Atlantis "
    "server, or its user, runs pull requests' code where Weirkey's runs are planned and applied; "
    "plan pull requests on another Atlantis server or user"
)

log = logging.getLogger(__name__)


def kind(runner: str) -> str:
    """Which runner token serves a run: Atlantis's, or the CI pipelines'."""
    return ATLANTIS if runner == "atlantis" else CI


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

    def open(
        self,
        grant: Grant,
        plan: dict[str, Any],
        runner: str,
        key: str,
        ref: str,
        run_key: str | None = None,
    ) -> str:
        """Open a run; returns its ID. Without `run_key`, the first step to claim it gets one."""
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
                key_hash=_token_hash(run_key) if run_key else None,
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

    def open_apply(self, run_id: str) -> dict[str, Any]:
        """Let a planned run's apply ticket be used: Weirkey is about to ask Atlantis to apply."""
        with self._factory() as s:
            run = _locked(s, run_id)
            if run.state == "planned":
                run.apply_opened = True
                s.commit()
            return snapshot(run)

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
    kinds: frozenset[str],
    run_id: str | None,
    runner: str | None,
    repository: str | None,
    project: str | None,
    branch: str | None,
    head_repository: str | None = None,
    workspace: str | None = None,
    pull_num: str | None = None,
    commit: str | None = None,
    run_key: str | None = None,
    apply_ticket: str | None = None,
) -> tuple[TerraformRun, str | None]:
    """Find the open run this step serves; returns it and the run key, if minted for this step.

    The first claim gets the key the step's plan needs, and so does a claim with the apply
    ticket its accepted plan gave; a claim of an already claimed run without either fails the
    run, unless its apply has started.
    """
    run: TerraformRun | None
    if run_id:
        run = _find(session, run_id)
        # Someone who starts the pipeline by hand with this run's ID, but another directory,
        # can't take the run over to apply the approved addresses there.
        if run is not None and run.workspace != workspace:
            run = None
    elif runner == "atlantis" and repository and project:
        # Only Atlantis runs are found by project; a CI run needs its ID, key and directory.
        key = lock_key(runner, repository, project)
        fork = head_repository is not None and head_repository.lower() != repository.lower()
        if ATLANTIS in kinds and (fork or _pull_request(pull_num)):
            _shared_atlantis(session, repository, project, pull_num)
        found = session.scalars(select(TerraformRun.id).where(TerraformRun.lock_key == key)).first()
        run = _find(session, found) if found else None
        # A fork's branch of the same name can't take over the run either, nor can a pull
        # request's plan: only Atlantis's run for Weirkey's API call.
        if run is not None and (fork or not _api_run(run, pull_num, commit)):
            run = None
    else:
        raise NotFoundError("name the run, or the runner, repository and project")
    # Only the branch Weirkey asked for: a pull request's pipeline can't take over the run.
    if run is not None and (run.ref != branch or kind(run.runner) not in kinds):
        run = None
    if run is None or run.state not in OPEN:
        raise NotFoundError("no open Weirkey run here; Weirkey runs this step itself")
    atlantis = kind(run.runner) == ATLANTIS
    if apply_ticket and run.claimed_at is not None:
        # Atlantis's apply phase plans again: the ticket the first plan gave, used up, gets the
        # step a new key for it.
        _use_ticket(session, run, apply_ticket)
        minted = new_key()
        run.key_hash = _token_hash(minted)
        _record(session, run, "claimed")
        session.commit()
        return run, minted
    if run.claimed_at is None:
        # Atlantis's API can't carry a key, so its first step gets one. A CI run's dispatched
        # key, which the CI system shows to anyone who can see the build, only claims the run:
        # the step gets a new key that only it holds, and the dispatched one works no more.
        if atlantis or _key_matches(run, run_key):
            minted = new_key()
            run.key_hash, run.claimed_at = _token_hash(minted), utcnow()
            _record(session, run, "claimed")
            session.commit()
            return run, minted
        raise NotFoundError("no open Weirkey run here; Weirkey runs this step itself")
    if _key_matches(run, run_key):
        return run, None
    if run.state != "applying":
        # Another step claimed this run first: whichever it was, neither may apply it now.
        label = "Atlantis run" if atlantis else "run"
        _end(session, run, f"a second step claimed this {label}; nothing was applied")
    raise NotFoundError("no open Weirkey run here; Weirkey runs this step itself")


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


def _pull_request(pull_num: str | None) -> bool:
    try:
        return int(pull_num or "") > 0
    except ValueError:
        return False


def _shared_atlantis(
    session: Session, repository: str, project: str, pull_num: str | None
) -> NoReturn:
    """A pull request's plan ran Weirkey's step: none of the repository's open runs may apply."""
    prefix = lock_key(ATLANTIS, repository, "")
    held = select(TerraformRun).where(TerraformRun.lock_key.startswith(prefix, autoescape=True))
    failed = []
    for run in session.scalars(held.with_for_update()).all():
        if run.state in ("dispatched", "planned"):
            _end(session, run, f"{SHARED}; nothing was applied", commit=False)
            failed.append(run.id)
    log.warning("%s (%s, project %s, pull request %s)", SHARED, repository, project, pull_num)
    evidence.record(
        session,
        "terraform.shared_runner",
        payload={
            "runner": ATLANTIS,
            "repository": repository,
            "project": project,
            "pull_num": pull_num,
            "failed_runs": failed,
        },
    )
    session.commit()
    raise ForbiddenError(SHARED)


def new_key() -> str:
    return secrets.token_urlsafe(32)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _matches(stored_hash: str | None, secret: str | None) -> bool:
    if stored_hash is None or not secret:
        return False
    return hmac.compare_digest(_token_hash(secret), stored_hash)


def _key_matches(run: TerraformRun, run_key: str | None) -> bool:
    return _matches(run.key_hash, run_key)


def _end(session: Session, run: TerraformRun, detail: str, commit: bool = True) -> None:
    run.state, run.detail, run.lock_key = "failed", detail, None
    _record(session, run, "failed", detail=detail)
    if commit:
        session.commit()


def _use_ticket(session: Session, run: TerraformRun, ticket: str) -> None:
    """Use up the run's apply ticket. An early one fails the run: something other than
    Weirkey's step holds it. A wrong or used one, which proves nothing, is only refused."""
    if run.state != "planned" or not _matches(run.ticket_hash, ticket):
        raise ConflictError(
            "an apply ticket that isn't this run's, or was used already, was sent; "
            "nothing was applied"
        )
    if kind(run.runner) == ATLANTIS and not run.apply_opened:
        detail = (
            "this run's apply ticket was used before Weirkey asked Atlantis to apply, "
            "so something else holds it; nothing was applied"
        )
        _end(session, run, detail)
        raise ConflictError(detail)
    run.ticket_hash = None


def _find(session: Session, run_id: str) -> TerraformRun | None:
    return session.get(TerraformRun, run_id, with_for_update=True, populate_existing=True)


def _locked(session: Session, run_id: str) -> TerraformRun:
    run = _find(session, run_id)
    if run is None:
        raise NotFoundError("no such run")
    return run


def _step_run(
    session: Session, run_id: str, kinds: frozenset[str], run_key: str | None
) -> TerraformRun:
    """The run, for the step that claimed it, holding its key and the runner token that serves
    it only. The key a CI run was dispatched with only claims it."""
    run = _find(session, run_id)
    if run is None or kind(run.runner) not in kinds or run.claimed_at is None:
        raise NotFoundError("no such run")
    if not _key_matches(run, run_key):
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
    kinds: frozenset[str],
    run_key: str | None,
    commit: str | None,
    plan_json: dict[str, Any],
    url: str | None = None,
    plan_digest: str | None = None,
) -> tuple[TerraformRun, str | None]:
    """Check a plan; returns the run and, if the step may apply it, its one-time apply ticket."""
    run = _step_run(session, run_id, kinds, run_key)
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
        if run.action != "terraform.plan" and not plan_digest:
            raise ExecutorError(
                "the Weirkey step sent no digest of its plan file; update weirkey on the runner. "
                "Nothing was applied"
            )
    except ExecutorError as exc:
        run.state, run.detail, run.lock_key = "refused", exc.detail, None
        _record(session, run, "refused", changes=found, detail=exc.detail, url=url)
        session.commit()
        return run, None
    run.state = "planned"
    ticket = None
    if run.action != "terraform.plan":
        # The key, which the step had while Terraform ran, works no more: only the ticket, once.
        ticket = new_key()
        run.key_hash, run.ticket_hash, run.plan_digest = None, _token_hash(ticket), plan_digest
    _record(session, run, "planned", changes=found, url=url)
    session.commit()
    return run, ticket


def start_apply(
    session: Session,
    run_id: str,
    kinds: frozenset[str],
    apply_ticket: str,
    plan_digest: str,
    commit: str | None,
) -> tuple[TerraformRun, str]:
    """Start the apply with the run's apply ticket, for the plan file Weirkey checked; returns
    the run and the token its outcome must be reported with."""
    run = _find(session, run_id)
    if run is None or kind(run.runner) not in kinds or run.claimed_at is None:
        raise NotFoundError("no such run")
    _use_ticket(session, run, apply_ticket)
    req = session.get(AccessRequest, run.request_id)
    detail = None
    if not hmac.compare_digest(plan_digest, run.plan_digest or ""):
        detail = "the plan file isn't the plan Weirkey checked; nothing was applied"
    elif run.commit != commit:
        detail = f"this run was planned from commit {run.commit}, not {commit}; nothing was applied"
    elif req is None or req.status is not RequestStatus.EXECUTING:
        status = req.status.value if req else "gone"
        detail = f"the request is {status}; nothing was applied"
    elif utcnow() >= _as_utc(run.expires_at):
        detail = "the request's window has ended; nothing was applied"
    if detail:
        # The ticket is used up either way.
        _end(session, run, detail)
        raise ConflictError(detail)
    token = new_key()
    run.state, run.apply_token_hash = "applying", _token_hash(token)
    _record(session, run, "applying")
    session.commit()
    return run, token


def finish(
    session: Session,
    run_id: str,
    kinds: frozenset[str],
    run_key: str | None,
    commit: str | None,
    ok: bool,
    detail: str | None,
    apply_token: str | None = None,
) -> TerraformRun:
    """The step's outcome: an apply that finished, or a plan or apply that failed."""
    run = _find(session, run_id)
    if run is not None and run.state == "applying" and kind(run.runner) in kinds:
        # Only the step that started an apply can say how it ended: its apply token, given
        # only to it, proves it, since the run key worked no more once its plan was accepted.
        if not _matches(run.apply_token_hash, apply_token):
            raise ConflictError("only the step that started this apply can report its outcome")
    else:
        run = _step_run(session, run_id, kinds, run_key)
    if run.state != "dispatched":
        _same_commit(run, commit)
    if run.state not in OPEN or (ok and run.state != "applying"):
        raise ConflictError(f"this run is {run.state}")
    run.state = "applied" if ok else "failed"
    run.detail, run.lock_key = detail, None
    _record(session, run, run.state, detail=detail)
    session.commit()
    return run
