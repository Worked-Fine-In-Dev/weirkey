import threading
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from kubernetes.client.exceptions import ApiException
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tests.test_flux import CONFIG, PLAN, FakeTofu
from weirkey_server.api.app import default_executors
from weirkey_server.connectors import Connector
from weirkey_server.errors import ExecutorError
from weirkey_server.execution import Grant, sweep
from weirkey_server.models import (
    AccessRequest,
    Actor,
    ActorKind,
    EvidenceEvent,
    FluxApproval,
    RequestStatus,
    utcnow,
)
from weirkey_server.terraform.flux import _Run


class Killed(BaseException):
    """The pod is killed: nothing after this, not even a finally block, reaches the cluster."""


@pytest.fixture
def request_id(session: Session) -> str:
    actor = Actor(kind=ActorKind.HUMAN, name="alice")
    session.add(actor)
    session.flush()
    req = AccessRequest(requester_id=actor.id, status=RequestStatus.EXECUTING)
    session.add(req)
    session.commit()
    return req.id


def flux_executors(app: Any, tofu: FakeTofu, sleep: Any) -> dict[str, Any]:
    executors = default_executors(
        app.state.settings, app.state.session_factory, [Connector("terraform", ("flux",))]
    )
    flux = executors["terraform"]._runners["flux"]
    flux._api, flux._sleep = (lambda plan: tofu), sleep
    return executors


def killed_mid_apply(app: Any, tofu: FakeTofu, request_id: str) -> None:
    """Weirkey approves the plan, then its pod dies while the controller applies."""
    tofu.applies = False

    def sleep(_: float) -> None:
        if tofu.spec.get("approvePlan"):
            real = tofu.patch_namespaced_custom_object
            tofu.dead_patch = real  # type: ignore[attr-defined]
            tofu.patch_namespaced_custom_object = dead  # type: ignore[method-assign]
            raise Killed

    def dead(*args: Any, **kw: Any) -> None:
        raise Killed

    executor = flux_executors(app, tofu, sleep)["terraform"]
    scope = {"action": "terraform.apply", "resources": ["aws_s3_bucket.logs"]}
    grant = Grant(request_id, "infra", dict(CONFIG), scope, utcnow() + timedelta(minutes=10))
    with pytest.raises(Killed):
        executor.run(grant, executor.plan(grant))
    tofu.patch_namespaced_custom_object = tofu.dead_patch  # type: ignore[attr-defined,method-assign]
    assert tofu.spec["approvePlan"] == PLAN  # left behind for any later plan at the revision


@pytest.fixture
def tofu() -> FakeTofu:
    return FakeTofu()


def later(monkeypatch: pytest.MonkeyPatch, minutes: int) -> None:
    now = utcnow() + timedelta(minutes=minutes)
    for module in ("weirkey_server.execution", "weirkey_server.terraform.flux"):
        monkeypatch.setattr(f"{module}.utcnow", lambda: now)


def test_sweeper_withdraws_an_approval_left_by_a_killed_pod(
    app: Any, tofu: FakeTofu, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed_mid_apply(app, tofu, request_id)
    app.state.executors = flux_executors(app, tofu, lambda s: None)
    later(monkeypatch, 5)
    sweep(app.state.session_factory, app.state.executors)
    assert "approvePlan" not in tofu.spec
    assert tofu.patches[-1]["spec"] == {"approvePlan": None}


def test_startup_withdraws_an_approval_left_by_a_killed_pod(
    app: Any, tofu: FakeTofu, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed_mid_apply(app, tofu, request_id)
    later(monkeypatch, 5)
    app.state.executors = flux_executors(app, tofu, lambda s: None)
    with TestClient(app):
        app.state.recovering.join(5)
        assert "approvePlan" not in tofu.spec


def test_startup_does_not_wait_for_recovery(
    app: Any, tofu: FakeTofu, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed_mid_apply(app, tofu, request_id)
    later(monkeypatch, 5)
    app.state.executors = flux_executors(app, tofu, lambda s: None)
    stalled = threading.Event()
    real = tofu.get_namespaced_custom_object

    def get(*args: Any, **kw: Any) -> Any:
        stalled.wait(5)  # an unreachable cluster
        return real(*args, **kw)

    tofu.get_namespaced_custom_object = get  # type: ignore[method-assign]
    with TestClient(app) as c:
        assert c.get("/healthz").status_code == 200
        assert tofu.spec["approvePlan"] == PLAN
        stalled.set()
        app.state.recovering.join(5)
    assert "approvePlan" not in tofu.spec


def records(app: Any) -> list[FluxApproval]:
    with app.state.session_factory() as s:
        return list(s.scalars(select(FluxApproval)))


def test_a_finished_run_leaves_no_record(app: Any, tofu: FakeTofu, request_id: str) -> None:
    executor = flux_executors(app, tofu, lambda s: None)["terraform"]
    scope = {"action": "terraform.apply", "resources": ["aws_s3_bucket.logs"]}
    grant = Grant(request_id, "infra", dict(CONFIG), scope, utcnow() + timedelta(minutes=10))
    assert executor.run(grant, executor.plan(grant))["applied"] is True
    assert records(app) == []


def test_the_record_is_written_before_the_approval(
    app: Any, tofu: FakeTofu, request_id: str
) -> None:
    seen: list[list[str]] = []
    real = tofu.patch_namespaced_custom_object

    def patch(*args: Any, **kw: Any) -> Any:
        if args[5].get("spec", {}).get("approvePlan"):
            seen.append([r.plan for r in records(app)])
        return real(*args, **kw)

    tofu.patch_namespaced_custom_object = patch  # type: ignore[method-assign]
    executor = flux_executors(app, tofu, lambda s: None)["terraform"]
    scope = {"action": "terraform.apply", "resources": ["aws_s3_bucket.logs"]}
    grant = Grant(request_id, "infra", dict(CONFIG), scope, utcnow() + timedelta(minutes=10))
    executor.run(grant, executor.plan(grant))
    assert seen == [[PLAN]]


def test_no_approval_without_a_record(app: Any, tofu: FakeTofu) -> None:
    executor = flux_executors(app, tofu, lambda s: None)["terraform"]
    scope = {"action": "terraform.apply", "resources": ["aws_s3_bucket.logs"]}
    grant = Grant("no-such-request", "infra", dict(CONFIG), scope, utcnow() + timedelta(minutes=10))
    with pytest.raises(ExecutorError, match="couldn't record its approval.*nothing was approved"):
        executor.run(grant, executor.plan(grant))
    assert "approvePlan" not in tofu.spec


def test_the_sweeper_leaves_a_watched_approval(app: Any, tofu: FakeTofu, request_id: str) -> None:
    killed_mid_apply(app, tofu, request_id)
    app.state.executors = flux_executors(app, tofu, lambda s: None)
    sweep(app.state.session_factory, app.state.executors)  # the run may still be alive
    assert tofu.spec["approvePlan"] == PLAN
    assert len(records(app)) == 1


def test_a_newer_approval_is_left_alone(
    app: Any, tofu: FakeTofu, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed_mid_apply(app, tofu, request_id)
    tofu.spec["approvePlan"] = "plan-main-0000000000"
    app.state.executors = flux_executors(app, tofu, lambda s: None)
    later(monkeypatch, 5)
    sweep(app.state.session_factory, app.state.executors)
    assert tofu.spec["approvePlan"] == "plan-main-0000000000"
    assert records(app) == [] and withdrawals(app, request_id) == []


def test_unreachable_cluster_is_retried(
    app: Any, tofu: FakeTofu, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed_mid_apply(app, tofu, request_id)
    app.state.executors = flux_executors(app, tofu, lambda s: None)
    later(monkeypatch, 5)
    tofu.error = ApiException(status=503, reason="Unavailable")
    sweep(app.state.session_factory, app.state.executors)
    assert tofu.spec["approvePlan"] == PLAN and len(records(app)) == 1
    tofu.error = None
    sweep(app.state.session_factory, app.state.executors)
    assert "approvePlan" not in tofu.spec and records(app) == []


def test_withdrawal_is_in_the_evidence_log(
    app: Any, tofu: FakeTofu, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed_mid_apply(app, tofu, request_id)
    app.state.executors = flux_executors(app, tofu, lambda s: None)
    later(monkeypatch, 5)
    sweep(app.state.session_factory, app.state.executors)
    assert withdrawals(app, request_id) == [PLAN]


def withdrawals(app: Any, request_id: str) -> list[str]:
    with app.state.session_factory() as s:
        stmt = select(EvidenceEvent).where(
            EvidenceEvent.request_id == request_id,
            EvidenceEvent.event_type == "terraform.approval_withdrawn",
        )
        return [e.payload["plan"] for e in s.scalars(stmt)]


def test_window_ending_while_recording_approves_nothing(
    app: Any, tofu: FakeTofu, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = _Run._remember

    def slow(self: _Run, pending: str) -> None:
        real(self, pending)
        later(monkeypatch, 60)

    monkeypatch.setattr(_Run, "_remember", slow)
    executor = flux_executors(app, tofu, lambda s: None)["terraform"]
    scope = {"action": "terraform.apply", "resources": ["aws_s3_bucket.logs"]}
    grant = Grant(request_id, "infra", dict(CONFIG), scope, utcnow() + timedelta(minutes=10))
    with pytest.raises(ExecutorError, match="window ended before Weirkey finished"):
        executor.run(grant, executor.plan(grant))
    assert "approvePlan" not in tofu.spec and records(app) == []


def test_a_run_approving_the_same_plan_during_recovery_keeps_it(
    app: Any, tofu: FakeTofu, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed_mid_apply(app, tofu, request_id)
    app.state.executors = flux_executors(app, tofu, lambda s: None)
    later(monkeypatch, 5)
    real = tofu.get_namespaced_custom_object

    def get(*args: Any, **kw: Any) -> Any:
        # A new run records and approves the same plan after recovery listed the rows.
        with app.state.session_factory() as s:
            row = FluxApproval(
                request_id=request_id, namespace="flux-system", terraform="pay", plan=PLAN
            )
            row.seen_at = utcnow() + timedelta(minutes=5)
            s.add(row)
            s.commit()
        tofu.get_namespaced_custom_object = real  # type: ignore[method-assign]
        return real(*args, **kw)

    tofu.get_namespaced_custom_object = get  # type: ignore[method-assign]
    sweep(app.state.session_factory, app.state.executors)
    assert tofu.spec["approvePlan"] == PLAN
    assert [r.seen_at > utcnow() for r in records(app)] == [True]


def test_a_withdrawal_is_logged_when_another_worker_drops_the_record(
    app: Any, tofu: FakeTofu, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed_mid_apply(app, tofu, request_id)
    app.state.executors = flux_executors(app, tofu, lambda s: None)
    later(monkeypatch, 5)
    real = tofu.patch_namespaced_custom_object

    def patch(*args: Any, **kw: Any) -> Any:
        out = real(*args, **kw)
        with app.state.session_factory() as s:  # a concurrent sweep sees it cleared, drops it
            s.execute(delete(FluxApproval))
            s.commit()
        return out

    tofu.patch_namespaced_custom_object = patch  # type: ignore[method-assign]
    sweep(app.state.session_factory, app.state.executors)
    assert "approvePlan" not in tofu.spec and withdrawals(app, request_id) == [PLAN]
