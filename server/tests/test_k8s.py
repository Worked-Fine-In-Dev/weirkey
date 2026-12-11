import base64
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
        system_config=system_config or {},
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
    deps = [("deployment", "payments"), ("deployment", "billing")]
    assert rules_for("kubernetes.rollout_restart", deps) == [
        {
            "api_groups": ["apps"],
            "resources": ["deployments"],
            "verbs": ["get", "patch"],
            "resource_names": ["billing", "payments"],
        }
    ]
    scale = rules_for("kubernetes.scale", deps)
    assert [r["resources"] for r in scale] == [["deployments"], ["deployments/scale"]]
    assert all(r["resource_names"] == ["billing", "payments"] for r in scale)
    logs = rules_for("kubernetes.pods.logs", [("pod", "p1"), ("deployment", "payments")])
    assert [r["resources"] for r in logs] == [["pods"], ["pods/log"]]
    assert all(r["verbs"] == ["get"] and r["resource_names"] == ["p1"] for r in logs)


def test_rules_refuse_mismatched_kinds_and_unknown_actions() -> None:
    with pytest.raises(InvalidInputError, match="only applies to deployments"):
        rules_for("kubernetes.rollout_restart", [("pod", "p1")])
    with pytest.raises(InvalidInputError, match="does not support"):
        rules_for("kubernetes.exec", [("deployment", "payments")])


def test_namespace_resolution() -> None:
    assert namespace_for(grant()) == "default"
    assert namespace_for(grant(system_config={"namespace": "apps"})) == "apps"
    assert (
        namespace_for(grant(params={"namespace": "shop"}, system_config={"namespace": "apps"}))
        == "shop"
    )
    with pytest.raises(InvalidInputError, match="invalid namespace"):
        namespace_for(grant(params={"namespace": "../kube-system"}))
    with pytest.raises(InvalidInputError, match="not allowed"):
        namespace_for(
            grant(params={"namespace": "kube-system"}, system_config={"namespaces": ["shop"]})
        )


def test_plan_is_deterministic_and_secret_free() -> None:
    g = grant(system_config={"context": "kind-weirkey", "server": "https://k8s", "token": "nope"})
    plan = KubernetesExecutor(
        api_client=lambda _: pytest.fail("plan must not call Kubernetes")
    ).plan(g)
    assert plan["service_account"] == f"weirkey-{g.request_id}"
    assert plan["namespace"] == "default"
    assert plan["system_config"] == {"context": "kind-weirkey", "in_cluster": None}
    assert "nope" not in json.dumps(plan)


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
    core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=ns)))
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
def test_restart_token_can_only_restart_the_named_deployment(cluster, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    executor, ns = cluster
    plan, cfg = issue(executor, grant(params={"namespace": ns}), tmp_path)

    ok = kubectl(cfg, "rollout", "restart", "deployment/payments")
    assert ok.returncode == 0, ok.stderr
    for denied in (
        ("rollout", "restart", "deployment/billing"),
        ("delete", "deployment", "payments"),
        ("get", "secrets"),
        ("get", "deployments", "-n", "default"),
    ):
        r = kubectl(cfg, *denied)
        assert r.returncode != 0 and "forbidden" in r.stderr, (denied, r.stderr)

    executor.revoke(plan)
    # RBAC is gone at once; the token itself stops authenticating once the API server
    # notices its ServiceAccount was deleted.
    assert "forbidden" in kubectl(cfg, "rollout", "restart", "deployment/payments").stderr
    for _ in range(60):
        after = kubectl(cfg, "get", "deployment", "payments")
        if "Unauthorized" in after.stderr or "must be logged in" in after.stderr:
            break
        time.sleep(1)
    else:
        pytest.fail(f"token still authenticates: {after.stderr}")
    executor.revoke(plan)  # idempotent


@live
def test_scale_token(cluster, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    executor, ns = cluster
    plan, cfg = issue(executor, grant("kubernetes.scale", params={"namespace": ns}), tmp_path)
    r = kubectl(cfg, "scale", "deployment/payments", "--replicas=2")
    assert r.returncode == 0, r.stderr
    assert "forbidden" in kubectl(cfg, "scale", "deployment/billing", "--replicas=2").stderr
    executor.revoke(plan)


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
    plan, cfg = issue(executor, grant("kubernetes.pods.logs", params={"namespace": ns}), tmp_path)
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
