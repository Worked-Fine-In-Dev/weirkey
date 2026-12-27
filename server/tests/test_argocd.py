from datetime import timedelta
from typing import Any

import httpx
import pytest

from weirkey_server.argocd import ArgoCdExecutor, parse_resource
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.gitops import ArgoCd
from weirkey_server.models import utcnow


def _grant(
    action: str = "argocd.sync",
    resources: list[str] | None = None,
    params: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    cancelled: bool = False,
) -> Grant:
    cfg = {"applications": ["payments", "web"]} if config is None else config
    return Grant(
        request_id="req-1",
        system_name="prod-argocd",
        system_config=cfg,
        scope={
            "action": action,
            "resources": resources if resources is not None else ["application/payments"],
            "duration_seconds": 900,
            "params": params or {},
        },
        expires_at=utcnow() + timedelta(minutes=15),
        cancelled=lambda: cancelled,
    )


def _client(handler: Any) -> ArgoCd:
    return ArgoCd(
        "https://argocd.example.com",
        "secret-token",
        transport=httpx.MockTransport(handler),
    )


def test_parse_resource_accepts_aliases() -> None:
    assert parse_resource("application/payments") == "payments"
    assert parse_resource("applications/web") == "web"
    assert parse_resource("app/my.app-1") == "my.app-1"
    with pytest.raises(InvalidInputError, match="unsupported Argo CD resource"):
        parse_resource("deployment/web")
    with pytest.raises(InvalidInputError, match="unsupported Argo CD resource"):
        parse_resource("application/../bad")


def test_plan_enforces_allowlist_and_guardrails() -> None:
    ex = ArgoCdExecutor(_client(lambda r: httpx.Response(200, json={})))

    with pytest.raises(InvalidInputError, match="not allowed"):
        ex.plan(_grant(resources=["application/kube-system"]))

    with pytest.raises(InvalidInputError, match="pruning is disabled"):
        ex.plan(_grant(params={"prune": True}))

    with pytest.raises(InvalidInputError, match="requires params.revision"):
        ex.plan(_grant(config={"applications": ["payments"], "require_revision": True}))

    with pytest.raises(InvalidInputError, match="invalid revision"):
        ex.plan(_grant(params={"revision": "main; rm -rf /"}))

    with pytest.raises(InvalidInputError, match="invalid revision"):
        ex.plan(_grant(params={"revision": "--upload-pack=evil"}))

    with pytest.raises(InvalidInputError, match="does not accept params"):
        ex.plan(_grant(params={"unexpected": 1}))

    with pytest.raises(InvalidInputError, match="one application per request"):
        ex.plan(
            _grant(
                action="argocd.rollback",
                resources=["application/payments", "application/web"],
                params={"history_id": 2},
            )
        )

    with pytest.raises(InvalidInputError, match="params.history_id"):
        ex.plan(_grant(action="argocd.rollback", params={"history_id": True}))

    with pytest.raises(InvalidInputError, match="no credentials are issued"):
        ex.issue(_grant(), {})


def test_sync_succeeds_after_polling_and_checks_project() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    polls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal polls
        body = req.read()
        parsed = None if not body else httpx.Response(200, content=body).json()
        calls.append((req.method, req.url.path, parsed))
        if req.method == "POST" and req.url.path.endswith("/sync"):
            return httpx.Response(200, json={"metadata": {"name": "payments"}})
        polls += 1
        if polls == 1:
            return httpx.Response(
                200,
                json={
                    "spec": {"project": "payments-proj"},
                    "status": {"operationState": {"phase": "Succeeded", "startedAt": "t0"}},
                },
            )
        if polls == 2:
            return httpx.Response(
                200,
                json={
                    "spec": {"project": "payments-proj"},
                    "status": {"operationState": {"phase": "Running", "startedAt": "t1"}},
                },
            )
        return httpx.Response(
            200,
            json={
                "spec": {"project": "payments-proj"},
                "status": {
                    "operationState": {
                        "phase": "Succeeded",
                        "startedAt": "t1",
                        "syncResult": {"revision": "abc1234"},
                    },
                    "sync": {"status": "Synced", "revision": "abc1234"},
                    "health": {"status": "Healthy"},
                },
            },
        )

    ex = ArgoCdExecutor(_client(handler), sleep=lambda _: None)
    grant = _grant(
        params={"revision": "abc1234", "prune": True},
        config={
            "applications": ["payments"],
            "project": "payments-proj",
            "allow_prune": True,
            "require_revision": True,
        },
    )
    plan = ex.plan(grant)
    result = ex.run(grant, plan)
    assert result["action"] == "argocd.sync"
    app_res = result["applications"][0]
    assert app_res["application"] == "payments"
    assert app_res["synced"] is True
    assert app_res["revision"] == "abc1234"
    assert app_res["health"] == "Healthy"
    assert app_res["prune"] is True
    post = [c for c in calls if c[0] == "POST"][0]
    assert post[2] == {
        "name": "payments",
        "prune": True,
        "dryRun": False,
        "revision": "abc1234",
    }


def test_sync_refuses_wrong_project() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"spec": {"project": "other-proj"}})

    ex = ArgoCdExecutor(_client(handler), sleep=lambda _: None)
    grant = _grant(config={"applications": ["payments"], "project": "payments-proj"})
    with pytest.raises(ExecutorError, match="in project 'other-proj', not 'payments-proj'"):
        ex.run(grant, ex.plan(grant))


def test_sync_dry_run_returns_immediately() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(
                200,
                json={
                    "status": {
                        "operationState": {
                            "phase": "Succeeded",
                            "syncResult": {"revision": "v1.2.3"},
                        },
                        "sync": {"status": "OutOfSync"},
                        "health": {"status": "Healthy"},
                    }
                },
            )
        return httpx.Response(200, json={"spec": {"project": "default"}})

    ex = ArgoCdExecutor(_client(handler), sleep=lambda _: None)
    grant = _grant(params={"dry_run": True})
    res = ex.run(grant, ex.plan(grant))
    assert res["applications"][0]["dry_run"] is True
    assert res["applications"][0]["synced"] is True
    assert res["applications"][0]["revision"] == "v1.2.3"


def test_sync_failure_raises_executor_error() -> None:
    polls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal polls
        if req.method == "POST":
            return httpx.Response(200, json={})
        polls += 1
        if polls == 1:
            return httpx.Response(200, json={"status": {}})
        return httpx.Response(
            200,
            json={
                "status": {
                    "operationState": {
                        "phase": "Failed",
                        "startedAt": "t1",
                        "message": "one or more objects failed to apply",
                    }
                }
            },
        )

    ex = ArgoCdExecutor(_client(handler), sleep=lambda _: None)
    grant = _grant()
    with pytest.raises(ExecutorError, match="one or more objects failed to apply"):
        ex.run(grant, ex.plan(grant))


def test_rollback_verifies_history_and_posts() -> None:
    posted: list[dict[str, Any]] = []
    polls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal polls
        if req.method == "POST" and req.url.path.endswith("/rollback"):
            posted.append(httpx.Response(200, content=req.read()).json())
            return httpx.Response(200, json={})
        polls += 1
        if polls == 1:
            return httpx.Response(
                200,
                json={
                    "status": {
                        "history": [{"id": 7, "revision": "deadbeef"}],
                        "operationState": {"phase": "Succeeded", "startedAt": "t0"},
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "status": {
                    "operationState": {
                        "phase": "Succeeded",
                        "startedAt": "t1",
                        "syncResult": {"revision": "deadbeef"},
                    },
                    "sync": {"status": "Synced", "revision": "deadbeef"},
                    "health": {"status": "Healthy"},
                }
            },
        )

    ex = ArgoCdExecutor(_client(handler), sleep=lambda _: None)
    grant = _grant(action="argocd.rollback", params={"history_id": 7})
    res = ex.run(grant, ex.plan(grant))
    assert posted == [{"name": "payments", "id": 7, "prune": False, "dryRun": False}]
    assert res["applications"][0]["history_id"] == 7
    assert res["applications"][0]["revision"] == "deadbeef"


def test_rollback_refuses_missing_history_id() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": {"history": [{"id": 1}]}})

    ex = ArgoCdExecutor(_client(handler), sleep=lambda _: None)
    grant = _grant(action="argocd.rollback", params={"history_id": 99})
    with pytest.raises(ExecutorError, match="no history entry 99"):
        ex.run(grant, ex.plan(grant))


def test_sync_refuses_revision_on_multi_source_app() -> None:
    posts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal posts
        if req.method == "POST":
            posts += 1
            return httpx.Response(200, json={})
        if req.url.path.endswith("/payments"):
            return httpx.Response(200, json={"spec": {"source": {"repoURL": "https://a"}}})
        return httpx.Response(
            200,
            json={"spec": {"sources": [{"repoURL": "https://a"}, {"repoURL": "https://b"}]}},
        )

    ex = ArgoCdExecutor(_client(handler), sleep=lambda _: None)
    grant = _grant(
        resources=["application/payments", "application/web"], params={"revision": "abc1234"}
    )
    with pytest.raises(ExecutorError, match="multiple sources"):
        ex.run(grant, ex.plan(grant))
    assert posts == 0


def test_sync_stops_before_retry_when_cancelled_during_sleep() -> None:
    posts = 0
    is_cancelled = False

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal posts
        if req.method == "POST":
            posts += 1
            return httpx.Response(400, json={"message": "another operation is already in progress"})
        return httpx.Response(200, json={"spec": {"project": "default"}})

    def cancel_on_sleep(_: float) -> None:
        nonlocal is_cancelled
        is_cancelled = True

    ex = ArgoCdExecutor(_client(handler), sleep=cancel_on_sleep)
    grant = Grant(
        request_id="req-1",
        system_name="prod-argocd",
        system_config={"applications": ["payments"]},
        scope={
            "action": "argocd.sync",
            "resources": ["application/payments"],
            "duration_seconds": 900,
            "params": {},
        },
        expires_at=utcnow() + timedelta(minutes=15),
        cancelled=lambda: is_cancelled,
    )
    with pytest.raises(ExecutorError, match="cancelled while waiting to sync"):
        ex.run(grant, ex.plan(grant))
    assert posts == 1


def test_sync_dry_run_failure_raises_executor_error() -> None:
    polls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal polls
        if req.method == "POST":
            return httpx.Response(
                200,
                json={"status": {"operationState": {"phase": "Running", "startedAt": "t1"}}},
            )
        polls += 1
        if polls == 1:
            return httpx.Response(200, json={"spec": {"project": "default"}})
        return httpx.Response(
            200,
            json={
                "status": {
                    "operationState": {
                        "phase": "Failed",
                        "startedAt": "t1",
                        "message": "dry-run validation failed",
                    }
                }
            },
        )

    ex = ArgoCdExecutor(_client(handler), sleep=lambda _: None)
    grant = _grant(params={"dry_run": True})
    with pytest.raises(ExecutorError, match="dry-run validation failed"):
        ex.run(grant, ex.plan(grant))


def test_batch_sync_rechecks_project_after_refresh() -> None:
    web_gets = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal web_gets
        if req.method == "POST":
            return httpx.Response(
                200,
                json={"status": {"operationState": {"phase": "Succeeded", "startedAt": "t1"}}},
            )
        if req.url.path.endswith("/payments"):
            return httpx.Response(200, json={"spec": {"project": "prod"}})
        web_gets += 1
        project = "prod" if web_gets == 1 else "other-proj"
        return httpx.Response(200, json={"spec": {"project": project}})

    ex = ArgoCdExecutor(_client(handler), sleep=lambda _: None)
    grant = _grant(
        resources=["application/payments", "application/web"],
        config={"applications": ["payments", "web"], "project": "prod"},
    )
    with pytest.raises(ExecutorError, match="is in project 'other-proj', not 'prod'"):
        ex.run(grant, ex.plan(grant))


def test_run_requires_argocd_config() -> None:
    ex = ArgoCdExecutor(ArgoCd(None, None))
    grant = _grant()
    with pytest.raises(ExecutorError, match="WEIRKEY_ARGOCD_URL"):
        ex.run(grant, ex.plan(grant))
