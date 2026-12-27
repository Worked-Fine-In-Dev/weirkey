from datetime import timedelta
from typing import Any

import pytest
from kubernetes.client.exceptions import ApiException

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.flux import REQUESTED_AT, FluxAppsExecutor, parse_resource
from weirkey_server.models import utcnow


def _grant(
    action: str = "flux.reconcile",
    resources: list[str] | None = None,
    params: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    cancelled: bool = False,
) -> Grant:
    cfg = (
        {
            "namespace": "flux-system",
            "resources": [
                "helmrelease/payments",
                "kustomization/apps",
                "helmrelease/missing",
            ],
        }
        if config is None
        else config
    )
    return Grant(
        request_id="req-1",
        system_name="prod-flux",
        system_config=cfg,
        scope={
            "action": action,
            "resources": resources if resources is not None else ["helmrelease/payments"],
            "duration_seconds": 900,
            "params": params or {},
        },
        expires_at=utcnow() + timedelta(minutes=15),
        cancelled=lambda: cancelled,
    )


class FakeKube:
    def __init__(self, objs: dict[tuple[str, str, str], dict[str, Any]]) -> None:
        self.objs = objs
        self.patches: list[tuple[str, str, str, str, dict[str, Any]]] = []
        self.after_patch: Any = None

    def get(
        self, group: str, version: str, namespace: str, plural: str, name: str
    ) -> dict[str, Any]:
        key = (namespace, plural, name)
        if key not in self.objs:
            raise ApiException(status=404, reason="Not Found")
        return self.objs[key]

    def patch(
        self,
        group: str,
        version: str,
        namespace: str,
        plural: str,
        name: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        self.patches.append((group, version, plural, name, body))
        key = (namespace, plural, name)
        obj = self.objs[key]
        if self.after_patch is not None:
            self.after_patch(obj, body)
        return obj


def test_parse_resource_accepts_flux_aliases() -> None:
    assert parse_resource("helmrelease/payments") == ("helmrelease", "payments")
    assert parse_resource("hr/payments") == ("helmrelease", "payments")
    assert parse_resource("kustomization/apps") == ("kustomization", "apps")
    assert parse_resource("ks/apps") == ("kustomization", "apps")
    with pytest.raises(InvalidInputError, match="unsupported Flux resource"):
        parse_resource("deployment/web")


def test_plan_enforces_namespace_and_resource_allowlist() -> None:
    ex = FluxAppsExecutor(None)

    with pytest.raises(InvalidInputError, match="config.resources"):
        ex.plan(_grant(config={"namespace": "flux-system"}))

    with pytest.raises(InvalidInputError, match="config.resources"):
        ex.plan(_grant(config={"namespace": "flux-system", "resources": []}))

    with pytest.raises(InvalidInputError, match="not allowed"):
        ex.plan(
            _grant(
                resources=["helmrelease/other"],
                config={"namespace": "flux-system", "resources": ["helmrelease/payments"]},
            )
        )

    with pytest.raises(InvalidInputError, match="namespace"):
        ex.plan(_grant(params={"namespace": "kube-system"}))

    with pytest.raises(InvalidInputError, match="does not accept params"):
        ex.plan(_grant(action="flux.suspend", params={"wait_seconds": 10}))

    with pytest.raises(InvalidInputError, match="no credentials are issued"):
        ex.issue(_grant(), {})

    plan = ex.plan(
        _grant(
            resources=["hr/payments", "ks/apps"],
            config={
                "namespace": "flux-system",
                "resources": ["helmrelease/payments", "kustomization/apps"],
                "api_versions": {"helmrelease": "v2beta2"},
            },
        )
    )
    assert plan["api_versions"]["helmrelease"] == "v2beta2"
    assert plan["api_versions"]["kustomization"] == "v1"


def test_reconcile_helmrelease_waits_for_ready() -> None:
    kube = FakeKube(
        {
            ("flux-system", "helmreleases", "payments"): {
                "metadata": {"name": "payments", "generation": 3},
                "spec": {"suspend": False},
                "status": {},
            }
        }
    )

    def complete(obj: dict[str, Any], body: dict[str, Any]) -> None:
        req_at = body["metadata"]["annotations"][REQUESTED_AT]
        obj["status"] = {
            "lastHandledReconcileAt": req_at,
            "lastAppliedRevision": "2.4.1",
            "conditions": [
                {
                    "type": "Ready",
                    "status": "True",
                    "observedGeneration": 3,
                    "reason": "ReconciliationSucceeded",
                    "message": "Helm upgrade succeeded",
                }
            ],
        }

    kube.after_patch = complete
    ex = FluxAppsExecutor(None, api=lambda _: kube, sleep=lambda _: None)
    grant = _grant(resources=["helmrelease/payments"])
    res = ex.run(grant, ex.plan(grant))
    assert res["action"] == "flux.reconcile"
    assert res["resources"][0]["ready"] is True
    assert res["resources"][0]["revision"] == "2.4.1"
    assert kube.patches[0][:4] == ("helm.toolkit.fluxcd.io", "v2", "helmreleases", "payments")


def test_reconcile_refuses_suspended_object() -> None:
    kube = FakeKube(
        {
            ("flux-system", "kustomizations", "apps"): {
                "metadata": {"name": "apps", "generation": 1},
                "spec": {"suspend": True},
                "status": {},
            }
        }
    )
    ex = FluxAppsExecutor(None, api=lambda _: kube, sleep=lambda _: None)
    grant = _grant(resources=["kustomization/apps"])
    with pytest.raises(ExecutorError, match="is suspended"):
        ex.run(grant, ex.plan(grant))


def test_reconcile_failure_raises_executor_error() -> None:
    kube = FakeKube(
        {
            ("flux-system", "kustomizations", "apps"): {
                "metadata": {"name": "apps", "generation": 2},
                "spec": {},
                "status": {},
            }
        }
    )

    def fail(obj: dict[str, Any], body: dict[str, Any]) -> None:
        req_at = body["metadata"]["annotations"][REQUESTED_AT]
        obj["status"] = {
            "lastHandledReconcileAt": req_at,
            "conditions": [
                {
                    "type": "Ready",
                    "status": "False",
                    "observedGeneration": 2,
                    "reason": "BuildFailed",
                    "message": "kustomize build failed",
                }
            ],
        }

    kube.after_patch = fail
    ex = FluxAppsExecutor(None, api=lambda _: kube, sleep=lambda _: None)
    grant = _grant(resources=["kustomization/apps"])
    with pytest.raises(ExecutorError, match="kustomize build failed"):
        ex.run(grant, ex.plan(grant))


def test_suspend_and_resume() -> None:
    kube = FakeKube(
        {
            ("flux-system", "helmreleases", "payments"): {
                "metadata": {"name": "payments", "generation": 4},
                "spec": {"suspend": False},
                "status": {},
            }
        }
    )
    ex = FluxAppsExecutor(None, api=lambda _: kube, sleep=lambda _: None)

    g_sus = _grant(action="flux.suspend", resources=["helmrelease/payments"])
    r_sus = ex.run(g_sus, ex.plan(g_sus))
    assert r_sus["resources"] == [{"resource": "helmrelease/payments", "suspended": True}]
    assert kube.patches[-1][4] == {"spec": {"suspend": True}}

    g_res = _grant(
        action="flux.resume",
        resources=["helmrelease/payments"],
        params={"reconcile": False},
    )
    r_res = ex.run(g_res, ex.plan(g_res))
    assert r_res["resources"] == [{"resource": "helmrelease/payments", "suspended": False}]
    assert kube.patches[-1][4] == {"spec": {"suspend": False}}


def test_reconcile_waits_through_transient_source_not_ready() -> None:
    obj: dict[str, Any] = {
        "metadata": {"name": "payments", "generation": 3},
        "spec": {"suspend": False},
        "status": {},
    }
    kube = FakeKube({("flux-system", "helmreleases", "payments"): obj})
    req_at_holder: list[str] = []

    def mark_transient(target: dict[str, Any], body: dict[str, Any]) -> None:
        req_at = body["metadata"]["annotations"][REQUESTED_AT]
        req_at_holder.append(req_at)
        target["status"] = {
            "lastHandledReconcileAt": req_at,
            "conditions": [
                {
                    "type": "Ready",
                    "status": "False",
                    "observedGeneration": 3,
                    "reason": "SourceNotReady",
                    "message": "HelmChart is not ready",
                }
            ],
        }

    def become_ready(_: float) -> None:
        obj["status"] = {
            "lastHandledReconcileAt": req_at_holder[0],
            "lastAppliedRevision": "2.5.0",
            "conditions": [
                {
                    "type": "Ready",
                    "status": "True",
                    "observedGeneration": 3,
                    "reason": "ReconciliationSucceeded",
                }
            ],
        }

    kube.after_patch = mark_transient
    ex = FluxAppsExecutor(None, api=lambda _: kube, sleep=become_ready)
    grant = _grant(resources=["helmrelease/payments"])
    res = ex.run(grant, ex.plan(grant))
    assert res["resources"][0]["ready"] is True
    assert res["resources"][0]["revision"] == "2.5.0"


def test_not_found_raises_executor_error() -> None:
    kube = FakeKube({})
    ex = FluxAppsExecutor(None, api=lambda _: kube, sleep=lambda _: None)
    grant = _grant(resources=["helmrelease/missing"])
    with pytest.raises(ExecutorError, match="not found in flux-system"):
        ex.run(grant, ex.plan(grant))
