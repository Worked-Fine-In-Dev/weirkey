import base64
import dataclasses
import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from kubernetes import client, config

from weirkey_server import k8s
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.k8s import (
    KubernetesExecutor,
    kubeconfig,
    label_selector,
    namespace_for,
    parse_resource,
    rules_for,
)
from weirkey_server.models import utcnow


def grant(
    action: str = "kubernetes.rollout_restart",
    resources: list[str] | None = None,
    params: dict[str, Any] | None = None,
    system_config: dict[str, Any] | None = None,
    minutes: int = 15,
) -> Grant:
    return Grant(
        request_id=str(uuid.uuid4()),
        system_name="staging-cluster",
        system_config=(
            system_config
            if system_config is not None
            else {"namespace": params["namespace"]}
            if params and "namespace" in params
            else {}
        ),
        scope={
            "action": action,
            "resources": resources or ["deployment/payments"],
            "duration_seconds": minutes * 60,
            "params": params or {},
        },
        expires_at=utcnow() + timedelta(minutes=minutes),
    )


@pytest.mark.parametrize(
    "ref",
    ["deployment/payments", "deploy/payments", "deployments.apps/payments", "Deployment/payments"],
)
def test_deployment_aliases(ref: str) -> None:
    assert parse_resource(ref) == ("deployment", "payments")


@pytest.mark.parametrize(
    "ref", ["payments", "statefulset/db", "deployment/", "deployment/Pay*", "deployment/a/b"]
)
def test_unsupported_resources(ref: str) -> None:
    with pytest.raises(InvalidInputError):
        parse_resource(ref)


def test_rules_name_only_the_requested_objects() -> None:
    logs = rules_for("kubernetes.pods.logs", [("pod", "p1"), ("deployment", "payments")])
    assert [r["resources"] for r in logs] == [["pods"], ["pods/log"]]
    assert all(r["verbs"] == ["get"] and r["resource_names"] == ["p1"] for r in logs)


def test_rules_refuse_unknown_actions() -> None:
    for action in ("kubernetes.exec", "kubernetes.rollout_restart", "kubernetes.scale"):
        with pytest.raises(InvalidInputError, match="does not support"):
            rules_for(action, [("deployment", "payments")])


def test_restart_and_scale_are_run_by_weirkey() -> None:
    executor = KubernetesExecutor(api_client=lambda _: pytest.fail("plan must not call Kubernetes"))
    deps = ["deployment/payments", "deploy/billing"]
    restart = executor.plan(grant(resources=deps, system_config={"namespace": "apps"}))
    assert restart == {
        "executor": "kubernetes",
        "mode": "run",
        "action": "kubernetes.rollout_restart",
        "namespace": "apps",
        "system_config": {"context": None, "in_cluster": None},
        "deployments": ["billing", "payments"],
    }
    scale = executor.plan(grant("kubernetes.scale", params={"replicas": 0}))
    assert scale["mode"] == "run" and scale["replicas"] == 0
    for bad in (None, -1, "3", True, 2.5):
        with pytest.raises(InvalidInputError, match="params.replicas"):
            executor.plan(grant("kubernetes.scale", params={"replicas": bad}))
    with pytest.raises(InvalidInputError, match="only applies to deployments"):
        executor.plan(grant(resources=["pod/p1"]))
    executor.revoke(restart)  # nothing to revoke, and no Kubernetes call


def test_namespace_resolution() -> None:
    assert namespace_for(grant()) == "default"
    assert namespace_for(grant(system_config={"namespace": "apps"})) == "apps"
    shop = grant(params={"namespace": "shop"}, system_config={"namespace": "apps"})
    with pytest.raises(InvalidInputError, match="not allowed"):
        namespace_for(shop)
    many = {"namespace": "apps", "namespaces": ["apps", "shop"]}
    assert namespace_for(grant(params={"namespace": "shop"}, system_config=many)) == "shop"
    with pytest.raises(InvalidInputError, match="not allowed"):
        namespace_for(grant(params={"namespace": "kube-system"}, system_config={}))
    with pytest.raises(InvalidInputError, match="invalid namespace"):
        namespace_for(grant(params={"namespace": "../kube-system"}))
    with pytest.raises(InvalidInputError, match="not allowed"):
        namespace_for(
            grant(params={"namespace": "kube-system"}, system_config={"namespaces": ["shop"]})
        )
    with pytest.raises(InvalidInputError, match="not allowed"):
        namespace_for(grant(system_config={"namespace": "apps", "namespaces": []}))


def test_namespaces_must_be_a_list_of_names() -> None:
    # A string would make the allowlist a substring match: "apps" is in "shop-apps".
    for bad in ("shop-apps", {"shop-apps": True}, ["shop-apps", 1]):
        cfg = {"namespace": "shop-apps", "namespaces": bad}
        for ns in ("apps", "shop-apps"):
            with pytest.raises(InvalidInputError, match="must be a list of names"):
                namespace_for(grant(params={"namespace": ns}, system_config=cfg))
    listed = {"namespace": "shop-apps", "namespaces": ["shop-apps"]}
    assert (
        namespace_for(grant(params={"namespace": "shop-apps"}, system_config=listed)) == "shop-apps"
    )
    with pytest.raises(InvalidInputError, match="not allowed"):
        namespace_for(grant(params={"namespace": "apps"}, system_config=listed))


def test_plan_is_deterministic_and_secret_free() -> None:
    g = grant(
        "kubernetes.pods.logs",
        resources=["pod/p1"],
        system_config={"context": "kind-weirkey", "server": "https://k8s", "token": "nope"},
    )
    plan = KubernetesExecutor(
        api_client=lambda _: pytest.fail("plan must not call Kubernetes")
    ).plan(g)
    assert plan["service_account"] == f"weirkey-{g.request_id}"
    assert plan["namespace"] == "default"
    assert plan["system_config"] == {"context": "kind-weirkey", "in_cluster": None}
    assert "nope" not in json.dumps(plan)


def test_service_account_namespace() -> None:
    executor = KubernetesExecutor(
        api_client=lambda _: pytest.fail("plan must not call Kubernetes"),
        access_namespace="weirkey-access",
    )

    def sa_ns(system_config: dict[str, Any]) -> str:
        g = grant("kubernetes.pods.logs", resources=["pod/p1"], system_config=system_config)
        result: str = executor.plan(g)["service_account_namespace"]
        return result

    assert sa_ns({"namespace": "apps"}) == "apps"  # kubeconfig systems keep the old place
    assert sa_ns({"namespace": "apps", "in_cluster": True}) == "weirkey-access"
    assert sa_ns({"in_cluster": True, "access_namespace": "wk-sa"}) == "wk-sa"
    assert sa_ns({"namespace": "apps", "access_namespace": "wk-sa"}) == "wk-sa"
    with pytest.raises(InvalidInputError, match="invalid access namespace"):
        sa_ns({"access_namespace": "../kube-system"})
    assert (
        KubernetesExecutor(api_client=lambda _: pytest.fail("no call")).plan(
            grant("kubernetes.pods.logs", resources=["pod/p1"], system_config={"in_cluster": True})
        )["service_account_namespace"]
        == "default"
    )


class _Recorder:
    def __init__(self, calls: list[tuple[str, str, Any]]) -> None:
        self._calls = calls

    def __getattr__(self, method: str) -> Any:
        def call(*args: Any, **_: Any) -> Any:
            if method == "create_namespaced_service_account_token":
                self._calls.append((method, args[1], args[0]))
                status = client.V1TokenRequestStatus(
                    token="tok", expiration_timestamp=utcnow() + timedelta(hours=1)
                )
                return client.AuthenticationV1TokenRequest(spec={}, status=status)
            if method.startswith("delete_"):
                self._calls.append((method, args[1], args[0]))
            else:
                self._calls.append((method, args[0], args[1]))
            return None

        return call


def test_service_account_and_token_live_in_the_access_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, Any]] = []
    monkeypatch.setattr(k8s.client, "CoreV1Api", lambda _: _Recorder(calls))
    monkeypatch.setattr(k8s.client, "RbacAuthorizationV1Api", lambda _: _Recorder(calls))
    executor = KubernetesExecutor(
        api_client=lambda _: client.ApiClient(client.Configuration(host="https://k8s")),
        access_namespace="weirkey-access",
    )
    g = grant(
        "kubernetes.pods.logs",
        resources=["pod/p1"],
        system_config={"in_cluster": True, "namespace": "apps"},
    )
    plan = executor.plan(g)
    cred = executor.issue(g, plan)
    assert cred.resources == ("pod/p1",)
    where = {method: ns for method, ns, _ in calls}
    assert where == {
        "create_namespaced_service_account": "weirkey-access",
        "create_namespaced_role": "apps",
        "create_namespaced_role_binding": "apps",
        "create_namespaced_service_account_token": "weirkey-access",
    }
    binding = next(body for method, _, body in calls if method == "create_namespaced_role_binding")
    assert [(s.name, s.namespace) for s in binding.subjects] == [
        (plan["service_account"], "weirkey-access")
    ]
    assert json.loads(cred.secret)["contexts"][0]["context"]["namespace"] == "apps"

    calls.clear()
    executor.revoke(plan)
    assert [(m, ns) for m, ns, _ in calls] == [
        ("delete_namespaced_role_binding", "apps"),
        ("delete_namespaced_role", "apps"),
        ("delete_namespaced_service_account", "weirkey-access"),
    ]
    # Plans recorded before access namespaces existed kept the ServiceAccount in the target.
    calls.clear()
    executor.revoke({k: v for k, v in plan.items() if k != "service_account_namespace"})
    assert calls[-1][:2] == ("delete_namespaced_service_account", "apps")


def test_label_selector_keeps_match_expressions() -> None:
    req = client.V1LabelSelectorRequirement
    selector = client.V1LabelSelector(
        match_labels={"tier": "web", "app": "payments"},
        match_expressions=[
            req(key="track", operator="In", values=["stable", "canary"]),
            req(key="env", operator="NotIn", values=["dev"]),
            req(key="owner", operator="Exists"),
            req(key="legacy", operator="DoesNotExist"),
        ],
    )
    assert label_selector(selector) == (
        "app=payments,tier=web,track in (stable,canary),env notin (dev),owner,!legacy"
    )


def test_kubeconfig_embeds_ca_and_token(tmp_path: Path) -> None:
    ca = tmp_path / "ca.crt"
    ca.write_bytes(b"CERT")
    cfg = client.Configuration()
    cfg.ssl_ca_cert = str(ca)
    doc = json.loads(kubeconfig("https://k8s:6443", cfg, "shop", "weirkey-x", "tok"))
    cluster = doc["clusters"][0]["cluster"]
    assert cluster == {
        "server": "https://k8s:6443",
        "certificate-authority-data": base64.b64encode(b"CERT").decode(),
    }
    assert doc["users"][0]["user"] == {"token": "tok"}
    assert doc["contexts"][0]["context"]["namespace"] == "shop"


def test_cancel_skips_deployments_not_started(monkeypatch: pytest.MonkeyPatch) -> None:
    scaled: list[str] = []

    class Apps:
        def __init__(self, _: Any) -> None:
            pass

        def read_namespaced_deployment_scale(self, name: str, ns: str, **_: Any) -> Any:
            return client.V1Scale(spec=client.V1ScaleSpec(replicas=1))

        def patch_namespaced_deployment_scale(self, name: str, *_: Any, **__: Any) -> None:
            scaled.append(name)

    monkeypatch.setattr(client, "AppsV1Api", Apps)
    executor = KubernetesExecutor(api_client=lambda _: client.ApiClient())
    deps = ["deployment/a", "deployment/b", "deployment/c"]
    g = grant("kubernetes.scale", resources=deps, params={"replicas": 2, "namespace": "apps"})
    checks = iter([False, True])
    g = dataclasses.replace(g, cancelled=lambda: next(checks))
    assert executor.run(g, executor.plan(g)) == {
        "namespace": "apps",
        "deployments": {"a": {"replicas_before": 1, "replicas": 2}},
        "cancelled": True,
        "not_started": ["b", "c"],
    }
    assert scaled == ["a"]


def test_unreachable_cluster_is_an_executor_error() -> None:
    def broken(_: dict[str, Any]) -> client.ApiClient:
        raise RuntimeError("no kubeconfig")

    executor = KubernetesExecutor(api_client=broken)
    g = grant()
    with pytest.raises(ExecutorError, match="no kubeconfig"):
        executor.issue(g, executor.plan(g))


# Against a real cluster (e.g. kind): WEIRKEY_TEST_KUBECONFIG=~/.kube/config
KUBECONFIG = os.environ.get("WEIRKEY_TEST_KUBECONFIG")
KUBECTL = shutil.which("kubectl") or "kubectl"
live = pytest.mark.skipif(
    not KUBECONFIG or not shutil.which("kubectl"),
    reason="needs WEIRKEY_TEST_KUBECONFIG and kubectl",
)


@pytest.fixture
def cluster() -> Iterator[tuple[KubernetesExecutor, str]]:
    api = config.new_client_from_config(config_file=KUBECONFIG)
    core, apps = client.CoreV1Api(api), client.AppsV1Api(api)
    ns = f"wk-test-{uuid.uuid4().hex[:8]}"
    for name in (ns, f"{ns}-access"):
        core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=name)))
    for name in ("payments", "billing"):
        labels = {"app": name}
        container = client.V1Container(name="app", image="registry.k8s.io/pause:3.10")
        spec = client.V1DeploymentSpec(
            replicas=1,
            selector=client.V1LabelSelector(match_labels=labels),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels=labels),
                spec=client.V1PodSpec(containers=[container]),
            ),
        )
        apps.create_namespaced_deployment(
            ns, client.V1Deployment(metadata=client.V1ObjectMeta(name=name), spec=spec)
        )
    try:
        yield KubernetesExecutor(KUBECONFIG), ns
    finally:
        core.delete_namespace(ns)
        core.delete_namespace(f"{ns}-access")


def kubectl(cfg: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [KUBECTL, "--kubeconfig", str(cfg), *args],
        capture_output=True,
        text=True,
        timeout=60,  # noqa: S607
    )


def issue(executor: KubernetesExecutor, g: Grant, tmp_path: Path) -> tuple[dict[str, Any], Path]:
    plan = executor.plan(g)
    cred = executor.issue(g, plan)
    assert cred.expires_at <= g.expires_at
    path = tmp_path / "kubeconfig"
    path.write_text(cred.secret)
    return plan, path


@live
def test_restart_changes_only_the_restart_annotation(cluster) -> None:  # type: ignore[no-untyped-def]
    executor, ns = cluster
    apps = client.AppsV1Api(config.new_client_from_config(config_file=KUBECONFIG))
    before = apps.read_namespaced_deployment("payments", ns).spec
    g = grant(params={"namespace": ns})
    result = executor.run(g, executor.plan(g))
    after = apps.read_namespaced_deployment("payments", ns).spec
    at = result["deployments"]["payments"]["restarted_at"]
    assert after.template.metadata.annotations == {"kubectl.kubernetes.io/restartedAt": at}
    assert after.template.spec.containers == before.template.spec.containers
    assert after.replicas == before.replicas
    assert apps.read_namespaced_deployment("billing", ns).spec.template.metadata.annotations is None


@live
def test_paused_deployment_is_not_restarted(cluster) -> None:  # type: ignore[no-untyped-def]
    executor, ns = cluster
    apps = client.AppsV1Api(config.new_client_from_config(config_file=KUBECONFIG))
    apps.patch_namespaced_deployment("billing", ns, {"spec": {"paused": True}})
    try:
        g = grant(resources=["deployment/billing"], params={"namespace": ns})
        with pytest.raises(ExecutorError, match="billing is paused"):
            executor.run(g, executor.plan(g))
        spec = apps.read_namespaced_deployment("billing", ns).spec
        assert spec.template.metadata.annotations is None
    finally:
        apps.patch_namespaced_deployment("billing", ns, {"spec": {"paused": False}})


@live
def test_scale_sets_the_approved_count(cluster) -> None:  # type: ignore[no-untyped-def]
    executor, ns = cluster
    apps = client.AppsV1Api(config.new_client_from_config(config_file=KUBECONFIG))
    g = grant("kubernetes.scale", params={"namespace": ns, "replicas": 3})
    result = executor.run(g, executor.plan(g))
    assert result["deployments"]["payments"] == {"replicas_before": 1, "replicas": 3}
    assert apps.read_namespaced_deployment("payments", ns).spec.replicas == 3
    assert apps.read_namespaced_deployment("billing", ns).spec.replicas == 1
    missing = grant(
        "kubernetes.scale",
        resources=["deployment/payments", "deployment/zz-missing"],  # changed in name order
        params={"namespace": ns, "replicas": 2},
    )
    with pytest.raises(ExecutorError, match="zz-missing: 404.*already changed: payments"):
        executor.run(missing, executor.plan(missing))


@live
def test_token_stops_working_after_revoke(cluster, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    executor, ns = cluster
    access = f"{ns}-access"
    g = grant(
        "kubernetes.pods.logs",
        resources=["pod/p1"],
        system_config={"namespace": ns, "access_namespace": access},
    )
    plan, cfg = issue(executor, g, tmp_path)
    core = client.CoreV1Api(config.new_client_from_config(config_file=KUBECONFIG))
    core.read_namespaced_service_account(plan["service_account"], access)
    assert "NotFound" in kubectl(cfg, "get", "pod", "p1").stderr  # allowed, just absent
    for denied in (
        ("get", "pod", "p2"),
        ("get", "secrets"),
        ("rollout", "restart", "deployment/payments"),
        ("get", "pods", "-n", "default"),
        ("get", "pods", "-n", access),
    ):
        r = kubectl(cfg, *denied)
        assert r.returncode != 0 and "forbidden" in r.stderr, (denied, r.stderr)

    executor.revoke(plan)
    # RBAC is gone at once; the token itself stops authenticating once the API server
    # notices its ServiceAccount was deleted.
    assert "forbidden" in kubectl(cfg, "get", "pod", "p1").stderr
    for _ in range(60):
        after = kubectl(cfg, "get", "pod", "p1")
        if "Unauthorized" in after.stderr or "must be logged in" in after.stderr:
            break
        time.sleep(1)
    else:
        pytest.fail(f"token still authenticates: {after.stderr}")
    executor.revoke(plan)  # idempotent


@live
def test_logs_token_reads_only_the_deployments_pods(cluster, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    executor, ns = cluster
    core = client.CoreV1Api(config.new_client_from_config(config_file=KUBECONFIG))
    for _ in range(90):
        pods = core.list_namespaced_pod(ns).items
        if len(pods) == 2 and all(p.status.phase == "Running" for p in pods):
            break
        time.sleep(1)
    # Carries the payments labels but isn't owned by the deployment.
    imposter = client.V1Pod(
        metadata=client.V1ObjectMeta(name="imposter", labels={"app": "payments"}),
        spec=client.V1PodSpec(
            containers=[client.V1Container(name="app", image="registry.k8s.io/pause:3.10")]
        ),
    )
    core.create_namespaced_pod(ns, imposter)
    g = grant("kubernetes.pods.logs", params={"namespace": ns})
    plan = executor.plan(g)
    cred = executor.issue(g, plan)
    cfg = tmp_path / "kubeconfig"
    cfg.write_text(cred.secret)
    payments = sorted(p.metadata.name for p in pods if p.metadata.labels["app"] == "payments")
    assert cred.resources == tuple(f"pod/{name}" for name in payments)
    assert kubectl(cfg, "logs", cred.resources[0]).returncode == 0
    names = {p.metadata.name: p.metadata.labels["app"] for p in pods}
    names["imposter"] = "imposter"
    for pod, app in names.items():
        r = kubectl(cfg, "logs", pod)
        if app == "payments":
            assert r.returncode == 0, r.stderr
        else:
            assert "forbidden" in r.stderr
    executor.revoke(plan)


@live
def test_failed_issue_leaves_nothing_behind(cluster) -> None:  # type: ignore[no-untyped-def]
    executor, ns = cluster
    g = grant("kubernetes.pods.logs", resources=["deployment/missing"], params={"namespace": ns})
    plan = executor.plan(g)
    with pytest.raises(ExecutorError, match="404"):
        executor.issue(g, plan)
    core = client.CoreV1Api(config.new_client_from_config(config_file=KUBECONFIG))
    assert plan["service_account"] not in {
        s.metadata.name for s in core.list_namespaced_service_account(ns).items
    }
