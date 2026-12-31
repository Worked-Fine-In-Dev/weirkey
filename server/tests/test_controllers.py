import dataclasses
import json
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from weirkey_server import controllers
from weirkey_server.controllers import (
    AckExecutor,
    AsoExecutor,
    CrossplaneExecutor,
    KccExecutor,
    parse_resource,
)
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow

BUCKETS = "buckets.s3.services.k8s.aws"
MINE = {"labels": {"app.kubernetes.io/managed-by": "weirkey"}}
SPEC = {"name": "acme-logs", "tagging": {"tagSet": [{"key": "team", "value": "payments"}]}}


def grant(
    action: str = "aws.apply",
    resources: list[str] | None = None,
    params: dict[str, Any] | None = None,
    system_config: dict[str, Any] | None = None,
    minutes: int = 15,
) -> Grant:
    return Grant(
        request_id=str(uuid.uuid4()),
        system_name="aws-staging",
        system_config={"namespace": "cloud", "kinds": [BUCKETS]}
        if system_config is None
        else system_config,
        scope={
            "action": action,
            "resources": resources or [f"{BUCKETS}/logs"],
            "duration_seconds": minutes * 60,
            "params": {"spec": SPEC} if params is None else params,
        },
        expires_at=utcnow() + timedelta(minutes=minutes),
    )


def no_cluster(_: dict[str, Any]) -> client.ApiClient:
    pytest.fail("plan must not call Kubernetes")


@pytest.mark.parametrize(
    ("ref", "parsed"),
    [
        (f"{BUCKETS}/logs", ("buckets", "s3.services.k8s.aws", "logs")),
        (
            "dbinstances.rds.services.k8s.aws/orders-db",
            ("dbinstances", "rds.services.k8s.aws", "orders-db"),
        ),
    ],
)
def test_resource_refs(ref: str, parsed: tuple[str, str, str]) -> None:
    assert parse_resource(ref, ".services.k8s.aws") == parsed


@pytest.mark.parametrize(
    "ref",
    [
        "buckets/logs",
        f"{BUCKETS}/",
        f"{BUCKETS}/Logs",
        f"{BUCKETS}/a/b",
        "deployments.apps/web",
        "buckets.evil-services.k8s.aws.example.com/logs",
        f"{BUCKETS}/*",
    ],
)
def test_unsupported_refs(ref: str) -> None:
    with pytest.raises(InvalidInputError):
        parse_resource(ref, ".services.k8s.aws")


def test_apply_plan_records_exactly_what_was_approved() -> None:
    g = grant(
        system_config={
            "namespace": "cloud",
            "kinds": [BUCKETS],
            "context": "kind-weirkey",
            "annotations": {"services.k8s.aws/region": "eu-west-1"},
            "token": "not copied",
        }
    )
    assert AckExecutor(api_client=no_cluster).plan(g) == {
        "executor": "ack",
        "mode": "run",
        "action": "aws.apply",
        "namespace": "cloud",
        "system_config": {"context": "kind-weirkey", "in_cluster": None},
        "resources": [f"{BUCKETS}/logs"],
        "annotations": {"services.k8s.aws/region": "eu-west-1"},
        "wait_seconds": 600,
        "spec": SPEC,
    }


@pytest.mark.parametrize(
    ("g", "match"),
    [
        (grant(action="aws.describe"), "does not support"),
        (grant(action="kubernetes.scale"), "does not support"),
        (
            grant(params={"spec": SPEC, "annotations": {"a": "b"}}),
            "does not take params annotations",
        ),
        (grant(params={"metadata": {}}), "does not take params metadata"),
        (grant(params={}), "params.spec"),
        (grant(params={"spec": "name: x"}), "params.spec"),
        (grant(resources=[f"{BUCKETS}/a", f"{BUCKETS}/b"]), "one resource"),
        (grant(resources=["dbinstances.rds.services.k8s.aws/db"]), "not allowed on aws-staging"),
        (grant(system_config={"namespace": "cloud"}), "lists no resource types"),
        (grant(params={"spec": SPEC, "namespace": "kube-system"}), "namespace 'kube-system'"),
        (
            grant(
                params={"spec": SPEC, "namespace": "apps"},
                system_config={
                    "namespace": "shop-apps",
                    "namespaces": "shop-apps",
                    "kinds": [BUCKETS],
                },
            ),
            "config.namespaces on aws-staging must be a list of names",
        ),
        (
            grant(system_config={"kinds": [BUCKETS], "annotations": {"a": 1}}),
            "config.annotations",
        ),
        (grant(system_config={"kinds": [BUCKETS], "wait_seconds": -1}), "wait_seconds"),
    ],
)
def test_plan_refuses(g: Grant, match: str) -> None:
    with pytest.raises(InvalidInputError, match=match):
        AckExecutor(api_client=no_cluster).plan(g)


def test_apply_plan_takes_an_empty_spec_for_defaults() -> None:
    assert AckExecutor(api_client=no_cluster).plan(grant(params={"spec": {}}))["spec"] == {}


def test_delete_plan_takes_several_resources_and_no_spec() -> None:
    g = grant(
        action="aws.delete", resources=[f"{BUCKETS}/b", f"{BUCKETS}/a", f"{BUCKETS}/a"], params={}
    )
    plan = AckExecutor(api_client=no_cluster).plan(g)
    assert plan["resources"] == [f"{BUCKETS}/a", f"{BUCKETS}/b"] and "spec" not in plan


def test_no_credentials_are_issued() -> None:
    executor = AckExecutor(api_client=no_cluster)
    g = grant()
    with pytest.raises(InvalidInputError, match="use execute"):
        executor.issue(g, executor.plan(g))


RGS = "resourcegroups.resources.azure.com"
POLICY = "serviceoperator.azure.com/reconcile-policy"


def aso_grant(**kw: Any) -> Grant:
    g = grant(
        action=kw.pop("action", "azure.apply"),
        resources=kw.pop("resources", [f"{RGS}/payments"]),
        params=kw.pop("params", {"spec": {"location": "westeurope"}}),
        system_config={"namespace": "cloud", "kinds": [RGS], **kw.pop("config", {})},
    )
    return g


def test_aso_plan() -> None:
    plan = AsoExecutor(api_client=no_cluster).plan(aso_grant())
    assert (plan["executor"], plan["action"], plan["resources"]) == (
        "aso",
        "azure.apply",
        [f"{RGS}/payments"],
    )
    assert plan["annotations"] == {POLICY: "manage"}


def test_aso_config_can_choose_the_reconcile_policy() -> None:
    cfg = {"annotations": {POLICY: "detach-on-delete", "serviceoperator.azure.com/x": "y"}}
    plan = AsoExecutor(api_client=no_cluster).plan(aso_grant(config=cfg))
    assert plan["annotations"] == cfg["annotations"]


@pytest.mark.parametrize(
    ("g", "match"),
    [
        (aso_grant(action="aws.apply"), "does not support"),
        (aso_grant(resources=[f"{BUCKETS}/logs"]), "group ending in .azure.com"),
        (aso_grant(resources=["storageaccounts.storage.azure.com/acme"]), "not allowed"),
    ],
)
def test_aso_plan_refuses(g: Grant, match: str) -> None:
    with pytest.raises(InvalidInputError, match=match):
        AsoExecutor(api_client=no_cluster).plan(g)


ACCOUNTS = "storageaccounts.storage.azure.com"
ARM_RGS = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups"
STAGING = f"{ARM_RGS}/staging"
OTHER = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/x"


def aso_spec(spec: dict[str, Any], **config: Any) -> Grant:
    return aso_grant(
        resources=[f"{ACCOUNTS}/acme"],
        params={"spec": spec},
        config={"kinds": [RGS, ACCOUNTS], **config},
    )


@pytest.mark.parametrize(
    ("g", "match"),
    [
        (aso_grant(params={"spec": {"azureName": "prod-rg"}}), "can't set azureName"),
        (
            aso_spec({"owner": {"armId": "/subscriptions/0000/resourceGroups/prod"}}),
            "spec.owner must be",
        ),
        (aso_spec({"owner": {"name": "payments", "armId": STAGING}}), "spec.owner must be"),
        (aso_spec({"owner": {}}), "spec.owner must be"),
        (aso_spec({"owner": "payments"}), "spec.owner must be"),
        (aso_spec({"owner": {"name": "Not_A_Name"}}), "spec.owner must be"),
        (
            aso_spec({"networkAcls": {"virtualNetworkRules": [{"reference": {"armId": STAGING}}]}}),
            r"spec.networkAcls.virtualNetworkRules\[0\].reference.armId .* outside",
        ),
        (
            aso_spec(
                {"xReference": {"armId": "/subscriptions/0000/resourceGroups/prod"}},
                arm_scopes=[STAGING],
            ),
            "outside the ARM scopes",
        ),
        (
            aso_spec({"xReference": {"armId": f"{STAGING}-old"}}, arm_scopes=[STAGING]),
            "outside the ARM scopes",
        ),
        (
            aso_spec({"xReference": {"armId": f"{STAGING}/../prod"}}, arm_scopes=[STAGING]),
            "outside the ARM scopes",
        ),
        (aso_spec({"xReference": {"armId": 1}}, arm_scopes=[STAGING]), "outside the ARM scopes"),
        (
            aso_spec(
                {"controlPlaneOperatorsReferences": {"op": {"armId": f"{STAGING}x/id"}}},
                arm_scopes=[STAGING],
            ),
            r"spec.controlPlaneOperatorsReferences.op.armId .* outside",
        ),
        (
            aso_spec({"controlPlaneOperatorsReferences": {"op": {"armId": "/providers/x"}}}),
            "outside the ARM scopes",
        ),
        (
            aso_spec(
                {
                    "identity": {
                        "ids": [
                            "/SUBSCRIPTIONS/11111111-1111-1111-1111-111111111111/resourceGroups/prod/id"
                        ]
                    }
                },
                arm_scopes=[STAGING],
            ),
            r"spec.identity.ids\[0\] .* outside",
        ),
        (
            aso_spec({"properties": {"source": f"see {STAGING}/x"}}),
            r"spec.properties.source .* outside",
        ),
        (
            aso_spec(
                {
                    "properties": {
                        "url": "https://management.azure.com/subscriptions/11111111-1111-1111-1111-111111111111/x"
                    }
                },
                arm_scopes=[STAGING],
            ),
            r"spec.properties.url .* outside",
        ),
        (
            aso_spec(
                {"properties": {"note": f"see {ARM_RGS}/rg(prod)/x"}},
                arm_scopes=[f"{ARM_RGS}/rg"],
            ),
            r"spec.properties.note '/subscriptions/.*/rg\(prod\)/x' is outside",
        ),
        *(
            (
                aso_spec({"properties": {"note": value}}, arm_scopes=[STAGING]),
                r"(?i)spec.properties.note '/subscriptions/1111.*' is outside",
            )
            for value in (
                f"/{OTHER}",
                f"x{OTHER}",
                f"see:x{OTHER}/y",
                OTHER.replace("/subscriptions/", "/subscriptions//"),
                OTHER.replace("/", "%2F"),
                OTHER.replace("/", "%2f").upper(),
                OTHER.replace("/", "%252F"),
                f"https://management.azure.com/{OTHER}",
            )
        ),
        (
            aso_spec({"xReference": {"armId": f"{STAGING}%2F..%2Fprod"}}, arm_scopes=[STAGING]),
            "outside the ARM scopes",
        ),
        (
            aso_spec({"properties": {"note": "%" + "25" * 4 + "41"}}, arm_scopes=[STAGING]),
            "percent-encoded more than 4 times",
        ),
        (aso_spec({}, arm_scopes=[f"{STAGING}%2F.."]), "config.arm_scopes must list ARM IDs"),
        (aso_spec({}, arm_scopes=["staging"]), "config.arm_scopes must list ARM IDs"),
        (aso_spec({}, arm_scopes=["/subscriptions/"]), "config.arm_scopes must list ARM IDs"),
        (aso_spec({}, arm_scopes=["/subscriptions"]), "config.arm_scopes must list ARM IDs"),
        (
            aso_spec({}, arm_scopes=["/subscriptions//resourceGroups/staging"]),
            "config.arm_scopes must list ARM IDs",
        ),
        (aso_spec({}, arm_scopes=["subscriptions/0000"]), "config.arm_scopes must list ARM IDs"),
        (aso_spec({}, arm_scopes=[f"{STAGING}/.."]), "config.arm_scopes must list ARM IDs"),
        (aso_spec({}, arm_scopes=STAGING), "config.arm_scopes must list ARM IDs"),
    ],
)
def test_aso_plan_refuses_specs_pointing_outside_the_system(g: Grant, match: str) -> None:
    with pytest.raises(InvalidInputError, match=match):
        AsoExecutor(api_client=no_cluster).plan(g)


@pytest.mark.parametrize(
    "g",
    [
        aso_spec({"owner": {"name": "payments"}, "location": "westeurope"}),
        aso_spec({"owner": {"name": "payments", "group": "resources.azure.com", "kind": "X"}}),
        aso_grant(params={"spec": {"azureName": "payments"}}, config={"allow_azure_name": True}),
        aso_spec(
            {
                "xReferences": [
                    {"armId": STAGING.upper() + "/providers/Microsoft.Network/virtualNetworks/v"}
                ]
            },
            arm_scopes=[STAGING],
        ),
        aso_grant(action="azure.delete", params={}),
        aso_spec({"tags": {"armId": "/subscriptions/1111"}, "x": {"armId": "anything"}}),
        aso_spec({"xReference": {"name": "vnet"}}),
        aso_spec(
            {"xReference": {"armId": f"{ARM_RGS}/rg%28prod%29/x"}, "note": "%" + "25" * 2 + "41"},
            arm_scopes=[f"{ARM_RGS}/rg%28prod%29"],
        ),
        aso_spec(
            {
                "properties": {
                    "a": f"x/{STAGING}/y",
                    "b": f"{STAGING}/y".replace("/", "%2F"),
                    "c": "/subscriptions/v1/subscriptions",
                },
                "xReference": {"armId": f"{STAGING}%2Fy"},
            },
            arm_scopes=[STAGING],
        ),
        aso_spec({"Tags": {"source": "/subscriptions/1111/resourceGroups/prod"}}),
        aso_spec(
            {"properties": {"route": "billing/subscriptions/v1", "path": "/subscriptions/v1"}}
        ),
        aso_spec(
            {"properties": {"note": f"in ({STAGING}/x), see '{STAGING}'"}}, arm_scopes=[STAGING]
        ),
        aso_spec(
            {"properties": {"note": f"in ({ARM_RGS}/rg(prod)/x)"}},
            arm_scopes=[f"{ARM_RGS}/rg(prod)"],
        ),
        aso_spec(
            {
                "controlPlaneOperatorsReferences": {"op": {"armId": f"{STAGING}/id"}},
                "identity": {"ids": [f"{STAGING.upper()}/id"]},
            },
            arm_scopes=[STAGING],
        ),
    ],
)
def test_aso_plan_allows_specs_within_the_system(g: Grant) -> None:
    AsoExecutor(api_client=no_cluster).plan(g)


class FakeCluster:
    """Just enough of CustomObjectsApi and ApisApi; `react` plays the controller."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.applied: list[dict[str, Any]] = []
        self.react: Any = lambda obj: None
        self.finalize = True
        self.versions, self.served = ["v1alpha1"], "v1alpha1"
        self.group, self.plural, self.kind = "s3.services.k8s.aws", "buckets", "Bucket"
        self.categories: list[str] | None = None

    def get_api_versions(self, **_: Any) -> Any:
        versions = [SimpleNamespace(version=v) for v in self.versions]
        group = SimpleNamespace(name=self.group, versions=versions)
        group.preferred_version = versions[0]
        return SimpleNamespace(groups=[group])

    def get_api_resources(self, group: str, version: str, **_: Any) -> Any:
        if version != self.served:
            return SimpleNamespace(resources=[])
        return SimpleNamespace(
            resources=[
                SimpleNamespace(
                    name=self.plural,
                    kind=self.kind,
                    namespaced=True,
                    categories=self.categories,
                )
            ]
        )

    def get_namespaced_custom_object(
        self, group: str, version: str, ns: str, plural: str, name: str, **_: Any
    ) -> Any:
        if name not in self.objects:
            raise ApiException(status=404, reason="Not Found")
        self.react(self.objects[name])
        return json.loads(json.dumps(self.objects[name]))

    def patch_namespaced_custom_object(
        self,
        group: str,
        version: str,
        ns: str,
        plural: str,
        name: str,
        body: dict[str, Any],
        **kw: Any,
    ) -> Any:
        assert kw["field_manager"] == "weirkey"
        assert kw["_content_type"] == "application/apply-patch+yaml"
        assert kw["_preload_content"] is False
        self.applied.append(body)
        obj = self.objects.setdefault(
            name, {"metadata": {"generation": 0, "uid": f"uid-{name}"}, "status": {}}
        )
        old = obj["metadata"]
        rv = body["metadata"].get("resourceVersion")
        if rv is not None and rv != old.get("resourceVersion"):
            raise ApiException(status=409, reason="Conflict")
        gen = old["generation"] + 1
        obj["metadata"] = {**body["metadata"], "generation": gen, "uid": old["uid"]}
        obj["metadata"]["resourceVersion"] = str(gen)
        obj["spec"] = body["spec"]
        return SimpleNamespace(data=json.dumps(obj).encode())

    def delete_namespaced_custom_object(
        self, group: str, version: str, ns: str, plural: str, name: str, **kw: Any
    ) -> Any:
        self.propagation = kw["body"].propagation_policy
        if kw["body"].preconditions.uid != self.objects[name]["metadata"]["uid"]:
            raise ApiException(status=409, reason="Conflict")
        if self.finalize:
            del self.objects[name]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeCluster:
    cluster = FakeCluster()
    monkeypatch.setattr(controllers.client, "CustomObjectsApi", lambda api: cluster)
    monkeypatch.setattr(controllers.client, "ApisApi", lambda api: cluster)
    return cluster


def executor() -> AckExecutor:
    return AckExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]


def run(g: Grant) -> dict[str, Any]:
    ex = executor()
    return ex.run(g, ex.plan(g))


def ready(obj: dict[str, Any], kind: str = "Ready") -> None:
    gen = obj["metadata"]["generation"]
    obj["status"] = {"conditions": [{"type": kind, "status": "True", "observedGeneration": gen}]}


def test_apply_sends_the_approved_spec_and_waits_for_ready(fake: FakeCluster) -> None:
    fake.react = ready
    cfg = {
        "namespace": "cloud",
        "kinds": [BUCKETS],
        "annotations": {"services.k8s.aws/region": "eu-west-1"},
    }
    out = run(grant(system_config=cfg))
    assert out == {
        "namespace": "cloud",
        "resources": {f"{BUCKETS}/logs": {"generation": 1, "ready": True}},
    }
    assert fake.applied == [
        {
            "apiVersion": "s3.services.k8s.aws/v1alpha1",
            "kind": "Bucket",
            "metadata": {
                "name": "logs",
                "namespace": "cloud",
                "labels": {"app.kubernetes.io/managed-by": "weirkey"},
                "annotations": {"services.k8s.aws/region": "eu-west-1"},
            },
            "spec": SPEC,
        }
    ]


def test_older_ack_runtimes_report_resource_synced(fake: FakeCluster) -> None:
    fake.react = lambda obj: ready(obj, "ACK.ResourceSynced")
    assert run(grant())["resources"][f"{BUCKETS}/logs"]["ready"] is True


def test_a_condition_about_an_earlier_spec_is_not_ready(fake: FakeCluster) -> None:
    fake.objects["logs"] = {
        "metadata": {**MINE, "generation": 1, "uid": "u1", "resourceVersion": "1"},
        "status": {"conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}]},
    }
    out = run(grant(system_config={"namespace": "cloud", "kinds": [BUCKETS], "wait_seconds": 0}))
    assert out["resources"][f"{BUCKETS}/logs"] == {"generation": 2, "ready": False}


def test_updates_and_deletes_only_touch_the_object_that_was_checked(
    fake: FakeCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = fake.get_namespaced_custom_object

    def replaced_after_check(*args: Any, **kw: Any) -> Any:
        found = fetch(*args, **kw)
        fake.objects["logs"] = {"metadata": {"generation": 1, "uid": "theirs"}}
        fake.objects["logs"]["metadata"]["resourceVersion"] = "9"
        return found

    for g in (grant(), grant(action="aws.delete", params={})):
        fake.objects["logs"] = {"metadata": {**MINE, "generation": 1, "uid": "u1"}}
        fake.objects["logs"]["metadata"]["resourceVersion"] = "1"
        monkeypatch.setattr(fake, "get_namespaced_custom_object", replaced_after_check)
        with pytest.raises(ExecutorError, match="409"):
            run(g)
        assert fake.objects["logs"]["metadata"]["uid"] == "theirs"
        monkeypatch.setattr(fake, "get_namespaced_custom_object", fetch)


def test_a_later_change_supersedes_the_request(fake: FakeCluster) -> None:
    def someone_else_applies(obj: dict[str, Any]) -> None:
        obj["metadata"]["generation"] = 2
        obj["spec"] = {**obj["spec"], "name": "something-else"}
        ready(obj)

    fake.react = someone_else_applies
    out = run(grant())
    assert out["resources"][f"{BUCKETS}/logs"] == {
        "generation": 1,
        "ready": False,
        "superseded_by_generation": 2,
    }


def test_defaults_the_controller_fills_in_dont_supersede(fake: FakeCluster) -> None:
    def late_initialize(obj: dict[str, Any]) -> None:
        if obj["metadata"]["generation"] == 1:
            obj["metadata"]["generation"] = 2
            obj["spec"] = {**obj["spec"], "objectOwnership": "BucketOwnerEnforced"}
        ready(obj)

    fake.react = late_initialize
    out = run(grant())
    assert out["resources"][f"{BUCKETS}/logs"] == {"generation": 1, "ready": True}


def test_terminal_error_fails_the_request(fake: FakeCluster) -> None:
    def terminal(obj: dict[str, Any]) -> None:
        obj["status"] = {
            "conditions": [
                {"type": "ACK.Terminal", "status": "True", "message": "BucketAlreadyExists"}
            ]
        }

    fake.react = terminal
    with pytest.raises(ExecutorError, match="could not apply it: BucketAlreadyExists"):
        run(grant())


def test_still_working_when_the_wait_ends(fake: FakeCluster) -> None:
    out = run(grant(system_config={"namespace": "cloud", "kinds": [BUCKETS], "wait_seconds": 0}))
    assert out["resources"][f"{BUCKETS}/logs"]["ready"] is False


def test_objects_weirkey_did_not_create_are_left_alone(fake: FakeCluster) -> None:
    fake.objects["logs"] = {"metadata": {"generation": 3, "labels": {"app": "gitops"}}}
    for g in (grant(), grant(action="aws.delete", params={})):
        with pytest.raises(ExecutorError, match="not created by Weirkey"):
            run(g)
    assert fake.applied == [] and "logs" in fake.objects


def test_custom_managed_labels_adopt_existing_objects_and_refuse_others(
    fake: FakeCluster,
) -> None:
    fake.react = ready
    cfg = {
        "namespace": "cloud",
        "kinds": [BUCKETS],
        "managed_labels": {"team": "payments", "managed-by": "platform"},
    }
    # Missing one of the required labels must still be refused.
    fake.objects["logs"] = {
        "metadata": {"generation": 3, "resourceVersion": "7", "labels": {"team": "payments"}}
    }
    for g in (grant(system_config=cfg), grant(action="aws.delete", params={}, system_config=cfg)):
        with pytest.raises(ExecutorError, match="managed_labels"):
            run(g)
    assert fake.applied == [] and "logs" in fake.objects

    fake.objects["logs"] = {
        "metadata": {
            "generation": 3,
            "resourceVersion": "8",
            "uid": "u2",
            "labels": {"team": "payments", "managed-by": "platform", "env": "prod"},
        }
    }
    out = run(grant(system_config=cfg))
    assert out["resources"][f"{BUCKETS}/logs"]["ready"] is True
    assert fake.applied[-1]["metadata"]["labels"] == {
        "team": "payments",
        "managed-by": "platform",
    }

    del_out = run(grant(action="aws.delete", params={}, system_config=cfg))
    assert del_out["resources"][f"{BUCKETS}/logs"]["deleted"] is True


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"team": ""},
        {"": "payments"},
        "team=payments",
        {"team": 1},
        {"bad key": "payments"},
        {"team": "bad value!"},
        {"-bad": "ok"},
        {"a/b/c": "ok"},
        {"BAD.PREFIX/team": "ok"},
        {"a" * 64: "ok"},
        {"team": "v" * 64},
    ],
)
def test_managed_labels_validation_refuses_empty_or_non_string(bad: Any) -> None:
    ex = AckExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = grant(system_config={"namespace": "cloud", "kinds": [BUCKETS], "managed_labels": bad})
    with pytest.raises(InvalidInputError, match="managed_labels"):
        ex.plan(g)


def test_delete_waits_for_the_controller(fake: FakeCluster) -> None:
    fake.objects["logs"] = {"metadata": {**MINE, "uid": "u1"}}
    g = grant(action="aws.delete", resources=[f"{BUCKETS}/logs", f"{BUCKETS}/gone"], params={})
    assert run(g)["resources"] == {
        f"{BUCKETS}/gone": {"deleted": True, "already_gone": True},
        f"{BUCKETS}/logs": {"deleted": True},
    }
    assert fake.objects == {}


def test_cancel_skips_deletes_not_started(fake: FakeCluster) -> None:
    fake.objects["a"] = {"metadata": {**MINE, "uid": "u1"}}
    fake.objects["b"] = {"metadata": {**MINE, "uid": "u2"}}
    checks = iter([False, True])
    g = grant(action="aws.delete", resources=[f"{BUCKETS}/a", f"{BUCKETS}/b"], params={})
    g = dataclasses.replace(g, cancelled=lambda: next(checks))
    assert run(g) == {
        "namespace": "cloud",
        "resources": {f"{BUCKETS}/a": {"deleted": True}},
        "cancelled": True,
        "not_started": [f"{BUCKETS}/b"],
    }
    assert list(fake.objects) == ["b"]


def test_delete_says_when_ack_keeps_the_aws_resource(fake: FakeCluster) -> None:
    retain = {"services.k8s.aws/deletion-policy": "retain"}
    fake.objects["logs"] = {"metadata": {**MINE, "uid": "u1", "annotations": retain}}
    out = run(grant(action="aws.delete", params={}))
    assert out["resources"] == {f"{BUCKETS}/logs": {"deleted": True, "cloud_resource_kept": True}}


def test_delete_still_finalizing_when_the_wait_ends(fake: FakeCluster) -> None:
    fake.finalize = False
    fake.objects["logs"] = {"metadata": {**MINE, "uid": "u1"}}
    cfg = {"namespace": "cloud", "kinds": [BUCKETS], "wait_seconds": 0}
    out = run(grant(action="aws.delete", params={}, system_config=cfg))
    assert out["resources"] == {f"{BUCKETS}/logs": {"deleted": False}}


def test_types_served_outside_the_preferred_version(fake: FakeCluster) -> None:
    fake.versions, fake.served = ["v1", "v1alpha1"], "v1alpha1"
    fake.react = ready
    run(grant())
    assert fake.applied[0]["apiVersion"] == "s3.services.k8s.aws/v1alpha1"
    fake.served = "v2"
    with pytest.raises(ExecutorError, match="has no namespaced resource buckets"):
        run(grant())


def test_missing_controller(fake: FakeCluster, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fake, "get_api_versions", lambda **_: SimpleNamespace(groups=[]))
    with pytest.raises(ExecutorError, match="is the controller installed"):
        run(grant())


def test_kubernetes_refusal_carries_its_message(
    fake: FakeCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kw: Any) -> None:
        exc = ApiException(status=422, reason="Unprocessable Entity")
        exc.body = json.dumps({"message": "spec.name: Invalid value: integer"})
        raise exc

    monkeypatch.setattr(fake, "patch_namespaced_custom_object", refuse)
    with pytest.raises(ExecutorError, match="422 spec.name: Invalid value: integer"):
        run(grant())


# Against a real cluster (e.g. kind): WEIRKEY_TEST_KUBECONFIG=~/.kube/config. There's no ACK
# controller; a stand-in CRD and a thread that sets status play its part.
KUBECONFIG = os.environ.get("WEIRKEY_TEST_KUBECONFIG")
live = pytest.mark.skipif(
    not KUBECONFIG or not shutil.which("kubectl"), reason="needs WEIRKEY_TEST_KUBECONFIG"
)
CRD = {
    "apiVersion": "apiextensions.k8s.io/v1",
    "kind": "CustomResourceDefinition",
    "metadata": {"name": BUCKETS},
    "spec": {
        "group": "s3.services.k8s.aws",
        "names": {
            "kind": "Bucket",
            "plural": "buckets",
            "singular": "bucket",
            "listKind": "BucketList",
        },
        "scope": "Namespaced",
        "versions": [
            {
                "name": "v1alpha1",
                "served": True,
                "storage": True,
                "subresources": {"status": {}},
                "schema": {
                    "openAPIV3Schema": {
                        "type": "object",
                        "properties": {
                            "spec": {
                                "type": "object",
                                "required": ["name"],
                                "properties": {"name": {"type": "string"}},
                                "x-kubernetes-preserve-unknown-fields": True,
                            },
                            "status": {
                                "type": "object",
                                "x-kubernetes-preserve-unknown-fields": True,
                            },
                        },
                    }
                },
            }
        ],
    },
}


@pytest.fixture
def cluster() -> Iterator[tuple[client.ApiClient, str]]:
    api = config.new_client_from_config(config_file=KUBECONFIG)
    ext, core = client.ApiextensionsV1Api(api), client.CoreV1Api(api)
    try:
        ext.create_custom_resource_definition(CRD)
    except ApiException as exc:
        if exc.status != 409:
            raise
    for _ in range(60):
        conds = ext.read_custom_resource_definition(BUCKETS).status.conditions or []
        if any(c.type == "Established" and c.status == "True" for c in conds):
            break
        time.sleep(0.5)
    ns = f"wk-test-{uuid.uuid4().hex[:8]}"
    core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=ns)))
    try:
        yield api, ns
    finally:
        core.delete_namespace(ns)


def controller(api: client.ApiClient, ns: str, name: str, stop: threading.Event) -> None:
    """Marks each new generation of the object Ready, like ACK does once AWS has caught up."""
    objects = client.CustomObjectsApi(api)
    while not stop.wait(0.2):
        try:
            obj = objects.get_namespaced_custom_object(
                "s3.services.k8s.aws", "v1alpha1", ns, "buckets", name
            )
        except ApiException:
            continue
        gen = obj["metadata"]["generation"]
        cond = {
            "type": "Ready",
            "status": "True",
            "observedGeneration": gen,
            "reason": "Synced",
            "lastTransitionTime": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "message": "",
        }
        objects.patch_namespaced_custom_object_status(
            "s3.services.k8s.aws",
            "v1alpha1",
            ns,
            "buckets",
            name,
            {"status": {"conditions": [cond]}},
        )


@live
def test_apply_update_and_delete_on_a_real_cluster(cluster, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    api, ns = cluster
    monkeypatch.setattr(controllers, "POLL_SECONDS", 0.2)
    objects = client.CustomObjectsApi(api)
    ex = AckExecutor(KUBECONFIG)
    cfg = {
        "namespace": ns,
        "kinds": [BUCKETS],
        "wait_seconds": 30,
        "annotations": {"services.k8s.aws/region": "eu-west-1"},
    }
    stop = threading.Event()
    thread = threading.Thread(target=controller, args=(api, ns, "logs", stop), daemon=True)
    thread.start()
    try:
        for gen, spec in ((1, SPEC), (2, {**SPEC, "versioning": {"status": "Enabled"}})):
            g = grant(params={"spec": spec}, system_config=cfg)
            out = ex.run(g, ex.plan(g))
            assert out["resources"][f"{BUCKETS}/logs"] == {"generation": gen, "ready": True}
            obj = objects.get_namespaced_custom_object(
                "s3.services.k8s.aws", "v1alpha1", ns, "buckets", "logs"
            )
            assert obj["spec"] == spec
            assert obj["metadata"]["annotations"] == {"services.k8s.aws/region": "eu-west-1"}
            assert obj["metadata"]["labels"] == {"app.kubernetes.io/managed-by": "weirkey"}
    finally:
        stop.set()
        thread.join()
    g = grant(action="aws.delete", params={}, system_config=cfg)
    assert ex.run(g, ex.plan(g))["resources"] == {f"{BUCKETS}/logs": {"deleted": True}}


@live
def test_real_cluster_refuses_invalid_specs_and_foreign_objects(cluster) -> None:  # type: ignore[no-untyped-def]
    api, ns = cluster
    ex = AckExecutor(KUBECONFIG)
    cfg = {"namespace": ns, "kinds": [BUCKETS], "wait_seconds": 0}
    g = grant(params={"spec": {"name": 7}}, system_config=cfg)
    with pytest.raises(ExecutorError, match="Kubernetes refused to change .*expected string"):
        ex.run(g, ex.plan(g))
    body = {
        "apiVersion": "s3.services.k8s.aws/v1alpha1",
        "kind": "Bucket",
        "metadata": {"name": "logs"},
        "spec": {"name": "theirs"},
    }
    client.CustomObjectsApi(api).create_namespaced_custom_object(
        "s3.services.k8s.aws", "v1alpha1", ns, "buckets", body
    )
    for g in (grant(system_config=cfg), grant(action="aws.delete", params={}, system_config=cfg)):
        with pytest.raises(ExecutorError, match="not created by Weirkey"):
            ex.run(g, ex.plan(g))


def aso_run(fake: FakeCluster, react: Any, **kw: Any) -> dict[str, Any]:
    fake.group, fake.plural, fake.kind = "resources.azure.com", "resourcegroups", "ResourceGroup"
    fake.react = react
    ex = AsoExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = aso_grant(**kw)
    return ex.run(g, ex.plan(g))


def aso_ready(status: str, severity: str) -> Any:
    def react(obj: dict[str, Any]) -> None:
        gen = obj["metadata"]["generation"]
        cond = {"type": "Ready", "status": status, "severity": severity, "observedGeneration": gen}
        obj["status"] = {"conditions": [{**cond, "message": "location is not allowed"}]}

    return react


def test_aso_ready(fake: FakeCluster) -> None:
    out = aso_run(fake, aso_ready("True", ""))
    assert out["resources"] == {f"{RGS}/payments": {"generation": 1, "ready": True}}
    assert fake.applied[0]["metadata"]["annotations"] == {POLICY: "manage"}
    assert fake.applied[0]["apiVersion"] == "resources.azure.com/v1alpha1"
    assert fake.applied[0]["kind"] == "ResourceGroup"


def test_aso_error_severity_fails(fake: FakeCluster) -> None:
    with pytest.raises(ExecutorError, match="aso controller could not apply it: location is not"):
        aso_run(fake, aso_ready("False", "Error"))


def test_aso_warning_severity_keeps_waiting(fake: FakeCluster) -> None:
    out = aso_run(fake, aso_ready("False", "Warning"), config={"wait_seconds": 0})
    assert out["resources"][f"{RGS}/payments"]["ready"] is False


def test_aso_delete_says_when_azure_keeps_the_resource(fake: FakeCluster) -> None:
    fake.group, fake.plural, fake.kind = "resources.azure.com", "resourcegroups", "ResourceGroup"
    detach = {"serviceoperator.azure.com/reconcile-policy": "detach-on-delete"}
    fake.objects["payments"] = {"metadata": {**MINE, "uid": "u1", "annotations": detach}}
    ex = AsoExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = aso_grant(action="azure.delete", params={})
    assert ex.run(g, ex.plan(g))["resources"] == {
        f"{RGS}/payments": {"deleted": True, "cloud_resource_kept": True}
    }


def test_aso_update_keeps_a_policy_someone_set(fake: FakeCluster) -> None:
    detach = {POLICY: "detach-on-delete"}
    fake.objects["payments"] = {
        "metadata": {
            **MINE,
            "generation": 1,
            "uid": "u1",
            "resourceVersion": "1",
            "annotations": detach,
        }
    }
    aso_run(fake, aso_ready("True", ""))
    assert fake.applied[0]["metadata"]["annotations"] == detach
    fake.applied.clear()
    aso_run(fake, aso_ready("True", ""), config={"annotations": {POLICY: "manage"}})
    assert fake.applied[0]["metadata"]["annotations"] == {POLICY: "manage"}  # admin's choice


def test_aso_skip_policy_refuses_apply(fake: FakeCluster) -> None:
    skip = {"serviceoperator.azure.com/reconcile-policy": "skip"}
    with pytest.raises(ExecutorError, match="won't apply its spec"):
        aso_run(fake, aso_ready("True", ""), config={"annotations": skip})
    fake.objects["payments"] = {
        "metadata": {**MINE, "generation": 1, "uid": "u1", "annotations": skip}
    }
    with pytest.raises(ExecutorError, match="won't apply its spec"):
        aso_run(fake, aso_ready("True", ""))
    assert fake.applied == []


def test_aso_delete_records_azure_deletion(fake: FakeCluster) -> None:
    fake.group, fake.plural, fake.kind = "resources.azure.com", "resourcegroups", "ResourceGroup"
    manage = {POLICY: "manage"}
    fake.objects["payments"] = {"metadata": {**MINE, "uid": "u1", "annotations": manage}}
    ex = AsoExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = aso_grant(action="azure.delete", params={})
    assert ex.run(g, ex.plan(g))["resources"] == {f"{RGS}/payments": {"deleted": True}}


def test_aso_delete_refuses_objects_without_a_policy(fake: FakeCluster) -> None:
    # ASO's cluster-wide default decides, so "deleted" might not be true in Azure.
    fake.group, fake.plural, fake.kind = "resources.azure.com", "resourcegroups", "ResourceGroup"
    fake.objects["payments"] = {"metadata": {**MINE, "uid": "u1"}}
    ex = AsoExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = aso_grant(action="azure.delete", params={})
    with pytest.raises(ExecutorError, match="no serviceoperator.azure.com/reconcile-policy"):
        ex.run(g, ex.plan(g))
    assert "payments" in fake.objects


GCS = "storagebuckets.storage.cnrm.cloud.google.com"


KCC_CONFIG = {
    "namespace": "cloud",
    "kinds": [GCS],
    "annotations": {"cnrm.cloud.google.com/project-id": "acme-weirkey"},
}


def kcc_run(fake: FakeCluster, react: Any, **kw: Any) -> dict[str, Any]:
    fake.group, fake.plural, fake.kind = (
        "storage.cnrm.cloud.google.com",
        "storagebuckets",
        "StorageBucket",
    )
    fake.react = react
    ex = KccExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = grant(
        action=kw.pop("action", "gcp.apply"),
        resources=[f"{GCS}/logs"],
        params=kw.pop("params", {"spec": {"location": "EU"}}),
        system_config={**KCC_CONFIG, **kw.pop("config", {})},
    )
    return ex.run(g, ex.plan(g))


def kcc_status(status: str, reason: str) -> Any:
    def react(obj: dict[str, Any]) -> None:
        cond = {"type": "Ready", "status": status, "reason": reason, "message": f"{reason} here"}
        obj["status"] = {"conditions": [cond], "observedGeneration": obj["metadata"]["generation"]}

    return react


def test_kcc_plan_refuses_other_clouds() -> None:
    g = grant(action="gcp.apply", resources=[f"{BUCKETS}/logs"], system_config={"kinds": [GCS]})
    with pytest.raises(InvalidInputError, match="cnrm.cloud.google.com, e.g. storagebuckets"):
        KccExecutor(api_client=no_cluster).plan(g)


def test_kcc_plan_binds_the_system_project() -> None:
    g = grant(action="gcp.apply", resources=[f"{GCS}/logs"], system_config=KCC_CONFIG)
    plan = KccExecutor(api_client=no_cluster).plan(g)
    assert plan["annotations"] == {"cnrm.cloud.google.com/project-id": "acme-weirkey"}


@pytest.mark.parametrize(
    ("config", "spec", "match"),
    [
        ({"annotations": {}}, {}, "names no Google project"),
        (
            {"annotations": {"cnrm.cloud.google.com/folder-id": "123"}},
            {},
            "names no Google project",
        ),
        (
            {
                "annotations": {
                    "cnrm.cloud.google.com/project-id": "acme-weirkey",
                    "cnrm.cloud.google.com/organization-id": "456",
                }
            },
            {},
            "can't set cnrm.cloud.google.com/organization-id",
        ),
        ({}, {"projectRef": {"external": "prod"}}, "can't set projectRef"),
        ({}, {"projectRef": {"name": "acme-weirkey"}}, "can't set projectRef"),
        ({}, {"location": "EU", "folderRef": {"external": "1"}}, "can't set folderRef"),
        ({}, {"organizationRef": {"external": "2"}}, "can't set organizationRef"),
    ],
)
def test_kcc_plan_refuses_other_scopes(config: Any, spec: Any, match: str) -> None:
    g = grant(
        action="gcp.apply",
        resources=[f"{GCS}/logs"],
        params={"spec": spec},
        system_config={**KCC_CONFIG, **config},
    )
    with pytest.raises(InvalidInputError, match=match):
        KccExecutor(api_client=no_cluster).plan(g)


@pytest.mark.parametrize("ref", ["acme-weirkey", "projects/acme-weirkey"])
def test_kcc_plan_allows_the_systems_own_project_ref(ref: str) -> None:
    spec = {"location": "EU", "projectRef": {"external": ref}}
    g = grant(
        action="gcp.apply",
        resources=[f"{GCS}/logs"],
        params={"spec": spec},
        system_config=KCC_CONFIG,
    )
    assert KccExecutor(api_client=no_cluster).plan(g)["spec"] == spec


IAM_MEMBERS = "iampolicymembers.iam.cnrm.cloud.google.com"


def kcc_plan(spec: dict[str, Any], **config: Any) -> dict[str, Any]:
    g = grant(
        action="gcp.apply",
        resources=[f"{IAM_MEMBERS}/grant"],
        params={"spec": spec},
        system_config={**KCC_CONFIG, "kinds": [GCS, IAM_MEMBERS], **config},
    )
    return KccExecutor(api_client=no_cluster).plan(g)


MEMBER = {"member": "user:mallory@acme.example", "role": "roles/owner"}


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ({"resourceRef": {"kind": "Project", "external": "acme-prod"}}, "can't set resourceRef:"),
        (
            {"resourceRef": {"kind": "Project", "external": "projects/acme-prod"}},
            "can't set resourceRef:",
        ),
        ({"resourceRef": {"kind": "Project", "name": "acme-weirkey"}}, "can't set resourceRef:"),
        ({"resourceRef": {"kind": "Folder", "external": "folders/1"}}, "can't set resourceRef:"),
        ({"resourceRef": {"kind": "Organization", "external": "2"}}, "can't set resourceRef:"),
        (
            {"resourceRef": {"kind": "StorageBucket", "external": "acme-prod-data"}},
            "can't set resourceRef:",
        ),
        (
            {
                "resourceRef": {
                    "kind": "StorageBucket",
                    "external": "//storage.googleapis.com/projects/_/buckets/acme-prod-data",
                }
            },
            "can't set resourceRef:",
        ),
        (
            {"resourceRef": {"kind": "StorageBucket", "name": "logs", "namespace": "prod"}},
            "can't set resourceRef:",
        ),
        (
            {
                "resourceRef": {
                    "kind": "PubSubTopic",
                    "external": "projects/acme-weirkey/topics/t",
                },
                "memberFrom": {
                    "serviceAccountRef": {"external": "projects/acme-prod/serviceAccounts/x"}
                },
            },
            "can't set memberFrom.serviceAccountRef:",
        ),
        (
            {"network": {"subnetworkRefs": [{"external": "projects/acme-prod/regions/r/s"}]}},
            r"can't set network.subnetworkRefs\[0\]:",
        ),
        ({"parent": {"folderRef": {"external": "folders/1"}}}, "can't set parent.folderRef:"),
        ({"x": {"sourceRef": {"external": "organizations/2"}}}, "can't set x.sourceRef:"),
        ({"resourceRef": {"kind": "Project", "external": 1}}, "can't set resourceRef:"),
        ({"resourceID": "acme-prod-data"}, "can't set resourceID"),
        (
            {"secretPaths": ["projects/acme-prod/secrets/kafka/versions/1"]},
            r"can't set secretPaths\[0\]:",
        ),
        ({"x": {"source": "//pubsub.googleapis.com/folders/1"}}, "can't set x.source:"),
        (
            {"resourceRef": {"external": "projects/debian-cloud/global/images/family/debian-12"}},
            "can't set resourceRef:",
        ),
        (
            {"x": {"image": "projects/debian-cloud/global/images/x/../../../projects/acme-prod/s"}},
            "can't set x.image:",
        ),
        (
            {"x": {"imageRef": {"external": "projects/acme-prod/global/images/private"}}},
            "can't set x.imageRef:",
        ),
        ({"x": {"image": "projects/my-images/global/images/family/base"}}, "can't set x.image:"),
        (
            {"x": {"pool": "projects/123456789/locations/global/workloadIdentityPools/p"}},
            "can't set x.pool:",
        ),
        (
            {
                "serviceAccount": {
                    "serviceAccountRef": {"external": "x@acme-prod.iam.gserviceaccount.com"}
                }
            },
            "can't set serviceAccount.serviceAccountRef:",
        ),
        (
            {
                "resourceRef": {"name": "logs"},
                "memberFrom": {
                    "serviceAccountRef": {"external": "x@acme-prod.iam.gserviceaccount.com"}
                },
            },
            "can't set memberFrom.serviceAccountRef:",
        ),
        (
            {"member": "serviceAccount:X@ACME-PROD.iam.gserviceaccount.com"},
            "can't set member:",
        ),
        (
            {"member": "serviceAccount:service-999@gcp-sa-pubsub.iam.gserviceaccount.com"},
            "can't set member:",
        ),
        ({"x": {"sa": "999-compute@developer.gserviceaccount.com"}}, "can't set x.sa:"),
        ({"x": {"sa": "bq-999@bigquery-encryption.iam.gserviceaccount.com"}}, "can't set x.sa:"),
        ({"x": {"sa": "acme-prod@appspot.gserviceaccount.com"}}, "can't set x.sa:"),
        ({"x": {"sa": "x@unknown.gserviceaccount.com"}}, "can't set x.sa:"),
        (
            {"member": "serviceAccount:acme-prod.svc.id.goog[ns/ksa]"},
            "can't set member:",
        ),
        (
            {"resourceRef": {"name": "logs"}, "bucketRef": {"external": "acme-prod-data"}},
            r"can't set bucketRef \(a bare external name; see config.allow_bare_refs\):",
        ),
        (
            {"resourceRef": {"name": "logs"}, "networkRef": {"external": "default"}},
            "can't set networkRef",
        ),
    ],
)
def test_kcc_plan_refuses_refs_outside_the_project(spec: dict[str, Any], match: str) -> None:
    with pytest.raises(InvalidInputError, match=match):
        kcc_plan({**MEMBER, **spec})


@pytest.mark.parametrize(
    ("spec", "config"),
    [
        ({"resourceRef": {"kind": "Project", "external": "projects/acme-weirkey"}}, {}),
        ({"resourceRef": {"kind": "StorageBucket", "name": "logs"}}, {}),
        ({"resourceRef": {"kind": "StorageBucket", "name": "logs", "namespace": "cloud"}}, {}),
        (
            {
                "resourceRef": {
                    "kind": "PubSubTopic",
                    "external": "projects/acme-weirkey/topics/t",
                }
            },
            {},
        ),
        (
            {"networkRef": {"external": "default"}, "resourceRef": {"name": "logs"}},
            {"allow_bare_refs": ["networkRef"]},
        ),
        (
            {
                "resourceRef": {"name": "logs"},
                "serviceAccount": {
                    "serviceAccountRef": {"external": "x@acme-weirkey.iam.gserviceaccount.com"}
                },
            },
            {"allow_service_accounts": ["x@acme-weirkey.iam.gserviceaccount.com"]},
        ),
        (
            {
                "resourceRef": {"name": "logs"},
                "memberFrom": {
                    "serviceAccountRef": {"external": "x@acme-weirkey.iam.gserviceaccount.com"}
                },
            },
            {"allow_service_accounts": ["X@acme-weirkey.iam.gserviceaccount.com"]},
        ),
        (
            {
                "resourceRef": {"name": "logs"},
                "member": "serviceAccount:service-123456789@gcp-sa-pubsub.iam.gserviceaccount.com",
                "x": {
                    "account": "123456789-compute@developer.gserviceaccount.com",
                    "pool": "serviceAccount:acme-weirkey.svc.id.goog[ns/ksa]",
                    "gcs": "service-123456789@gs-project-accounts.iam.gserviceaccount.com",
                    "bq": "bq-123456789@bigquery-encryption.iam.gserviceaccount.com",
                },
            },
            {
                "project_number": "123456789",
                "allow_service_accounts": [
                    "service-123456789@gcp-sa-pubsub.iam.gserviceaccount.com",
                    "123456789-compute@developer.gserviceaccount.com",
                    "service-123456789@gs-project-accounts.iam.gserviceaccount.com",
                    "bq-123456789@bigquery-encryption.iam.gserviceaccount.com",
                ],
            },
        ),
        ({"resourceRef": {"name": "logs"}, "resourceID": "acme-logs"}, {"allow_resource_id": True}),
        (
            {
                "resourceRef": {"name": "logs"},
                "labels": {"external": "organizations/2", "namespace": "prod", "folderRef": "x"},
                "nodeConfig": {"labels": {"external": "projects/acme-prod", "kind": "Folder"}},
            },
            {},
        ),
        (
            {
                "resourceRef": {"name": "logs"},
                "secretPaths": ["projects/acme-weirkey/secrets/kafka/versions/1"],
                "annotations": {"note": "projects/acme-prod/secrets/s"},
                "Tags": {"from": "organizations/2"},
            },
            {},
        ),
        (
            {
                "resourceRef": {"name": "logs"},
                "bootDisk": {
                    "sourceImageRef": {"external": "projects/debian-cloud/global/images/family/d"},
                    "image": "https://www.googleapis.com/compute/v1/projects/cos-cloud/global/images/c",
                },
                "website": {"notFoundPage": "folders/404.html", "x": "site/organizations/a1"},
            },
            {},
        ),
        (
            {
                "resourceRef": {"name": "logs"},
                "imageRef": {"external": "projects/my-images/global/images/family/base"},
                "image": "projects/windows-cloud/global/images/family/windows-2022",
            },
            {"image_projects": ["my-images"]},
        ),
        (
            {
                "resourceRef": {"external": "projects/123456789/locations/global/p"},
                "x": {"pool": "projects/123456789/locations/global/workloadIdentityPools/p"},
                "projectRef": {"external": "projects/123456789"},
            },
            {"project_number": "123456789"},
        ),
    ],
)
def test_kcc_plan_allows_refs_within_the_project(
    spec: dict[str, Any], config: dict[str, Any]
) -> None:
    assert kcc_plan({**MEMBER, **spec}, **config)["spec"] == {**MEMBER, **spec}


def test_kcc_ready_from_status_observed_generation(fake: FakeCluster) -> None:
    out = kcc_run(fake, kcc_status("True", "UpToDate"))
    assert out["resources"] == {f"{GCS}/logs": {"generation": 1, "ready": True}}
    assert fake.applied[0]["apiVersion"] == "storage.cnrm.cloud.google.com/v1alpha1"


@pytest.mark.parametrize("reason", ["ManagementConflict", "DependencyInvalid"])
def test_kcc_conflicts_fail(fake: FakeCluster, reason: str) -> None:
    with pytest.raises(ExecutorError, match=f"kcc controller could not apply it: {reason} here"):
        kcc_run(fake, kcc_status("False", reason))


def test_kcc_retried_failures_keep_waiting(fake: FakeCluster) -> None:
    out = kcc_run(fake, kcc_status("False", "UpdateFailed"), config={"wait_seconds": 0})
    assert out["resources"][f"{GCS}/logs"]["ready"] is False


def test_kcc_delete_says_when_gcp_keeps_the_resource(fake: FakeCluster) -> None:
    fake.objects["logs"] = {
        "metadata": {
            **MINE,
            "uid": "u1",
            "annotations": {
                "cnrm.cloud.google.com/project-id": "acme-weirkey",
                "cnrm.cloud.google.com/deletion-policy": "abandon",
            },
        }
    }
    out = kcc_run(fake, lambda obj: None, action="gcp.delete", params={})
    assert out["resources"] == {f"{GCS}/logs": {"deleted": True, "cloud_resource_kept": True}}


@pytest.mark.parametrize(
    "existing",
    [
        {"metadata": {"uid": "u1", "labels": {"team": "payments"}}},
        {
            "metadata": {
                "uid": "u1",
                "labels": {"team": "payments"},
                "annotations": {"cnrm.cloud.google.com/project-id": "other-project"},
            }
        },
        {
            "metadata": {
                "uid": "u1",
                "labels": {"team": "payments"},
                "annotations": {
                    "cnrm.cloud.google.com/project-id": "acme-weirkey",
                    "cnrm.cloud.google.com/folder-id": "12345",
                },
            }
        },
        {
            "metadata": {
                "uid": "u1",
                "labels": {"team": "payments"},
                "annotations": {"cnrm.cloud.google.com/project-id": "acme-weirkey"},
            },
            "spec": {"projectRef": {"external": "other-project"}},
        },
    ],
)
def test_kcc_adopted_object_from_another_project_is_refused(
    fake: FakeCluster, existing: dict[str, Any]
) -> None:
    fake.objects["logs"] = existing
    cfg = {"managed_labels": {"team": "payments"}}
    for kw in ({"action": "gcp.delete", "params": {}}, {"action": "gcp.apply"}):
        with pytest.raises(ExecutorError, match="not scoped to project acme-weirkey"):
            kcc_run(fake, lambda obj: None, config=cfg, **kw)
    assert "logs" in fake.objects and fake.applied == []


def test_kcc_adopted_object_with_own_project_ref_is_allowed(fake: FakeCluster) -> None:
    fake.objects["logs"] = {
        "metadata": {
            "uid": "u1",
            "generation": 1,
            "resourceVersion": "5",
            "labels": {"team": "payments"},
            "annotations": {"cnrm.cloud.google.com/project-id": "acme-weirkey"},
        },
        "spec": {"projectRef": {"external": "projects/acme-weirkey"}},
    }
    cfg = {"managed_labels": {"team": "payments"}}
    out = kcc_run(fake, ready, config=cfg, action="gcp.apply")
    assert out["resources"][f"{GCS}/logs"]["ready"] is True
    del_out = kcc_run(fake, lambda obj: None, config=cfg, action="gcp.delete", params={})
    assert del_out["resources"][f"{GCS}/logs"]["deleted"] is True


@pytest.mark.parametrize("number", ["12a", "", True, ["1"]])
def test_kcc_plan_refuses_a_bad_project_number(number: Any) -> None:
    with pytest.raises(InvalidInputError, match="config.project_number"):
        kcc_plan({"resourceRef": {"name": "logs"}}, project_number=number)


@pytest.mark.parametrize("projects", ["my-images", [""], ["a/b"], [1]])
def test_kcc_plan_refuses_bad_image_projects(projects: Any) -> None:
    with pytest.raises(InvalidInputError, match="config.image_projects"):
        kcc_plan({"resourceRef": {"name": "logs"}}, image_projects=projects)


def test_kcc_plan_refuses_other_projects_sa_with_bare_refs_allowed() -> None:
    spec = {"serviceAccountRef": {"external": "x@acme-prod.iam.gserviceaccount.com"}}
    with pytest.raises(InvalidInputError, match="can't set serviceAccountRef:"):
        kcc_plan({**MEMBER, **spec}, allow_bare_refs=["serviceAccountRef"])


def test_kcc_plan_allows_a_domain_scoped_projects_accounts() -> None:
    spec = {
        **MEMBER,
        "resourceRef": {"name": "logs"},
        "serviceAccountRef": {"external": "x@proj.example.com.iam.gserviceaccount.com"},
    }
    annotations = {"cnrm.cloud.google.com/project-id": "example.com:proj"}
    accounts = ["x@proj.example.com.iam.gserviceaccount.com"]
    assert kcc_plan(spec, annotations=annotations, allow_service_accounts=accounts)["spec"] == spec


@pytest.mark.parametrize("fields", ["networkRef", ["resourceRef"], ["labels"], [1]])
def test_kcc_plan_refuses_bad_allow_bare_refs(fields: Any) -> None:
    with pytest.raises(InvalidInputError, match="config.allow_bare_refs"):
        kcc_plan({"resourceRef": {"name": "logs"}}, allow_bare_refs=fields)


BQ_DATASETS = "bigquerydatasets.bigquery.cnrm.cloud.google.com"
BQ_JOBS = "bigqueryjobs.bigquery.cnrm.cloud.google.com"
BQ_TABLES = "bigquerytables.bigquery.cnrm.cloud.google.com"
PUBSUB_SUBS = "pubsubsubscriptions.pubsub.cnrm.cloud.google.com"


def kcc_plan_kind(kind: str, spec: dict[str, Any], **config: Any) -> dict[str, Any]:
    g = grant(
        action="gcp.apply",
        resources=[f"{kind}/x"],
        params={"spec": spec},
        system_config={**KCC_CONFIG, "kinds": [kind], **config},
    )
    return KccExecutor(api_client=no_cluster).plan(g)


def bq_query(sql: str) -> dict[str, Any]:
    return {"query": {"query": sql, "useLegacySql": False}}


@pytest.mark.parametrize(
    ("kind", "spec", "match"),
    [
        (
            BQ_DATASETS,
            {"access": [{"view": {"projectId": "other", "datasetId": "d", "tableId": "t"}}]},
            r"can't set access\[0\].view.projectId:",
        ),
        (
            BQ_DATASETS,
            {"access": [{"dataset": {"dataset": {"projectId": "acme-prod", "datasetId": "d"}}}]},
            r"can't set access\[0\].dataset.dataset.projectId:",
        ),
        (BQ_DATASETS, {"access": [{"routine": {"projectId": 7}}]}, "projectId:"),
        (BQ_DATASETS, {"x": {"project": "acme-prod"}}, "can't set x.project:"),
        (BQ_DATASETS, {"x": {"project_id": "acme-prod"}}, "can't set x.project_id:"),
        (BQ_DATASETS, {"x": {"projectNumber": "999"}}, "can't set x.projectNumber:"),
        (BQ_DATASETS, {"x": {"projectId": {"external": "acme-weirkey"}}}, "x.projectId:"),
        (
            BQ_JOBS,
            bq_query("DELETE FROM `acme-prod.payments.ledger` WHERE true"),
            "allow_job_kinds",
        ),
        (
            BQ_TABLES,
            {"view": {"query": "SELECT * FROM `acme-prod.payments.ledger`"}},
            "can't set view.query:",
        ),
        (
            BQ_TABLES,
            {"materializedView": {"query": "SELECT * FROM `acme-prod`.payments.ledger"}},
            "can't set materializedView.query:",
        ),
        (
            BQ_TABLES,
            {"view": {"query": "SELECT * FROM [acme-prod:payments.ledger]"}},
            "can't set view.query:",
        ),
        (
            BQ_TABLES,
            {"view": {"query": "SELECT * FROM `evil.example:p.payments.ledger`"}},
            "can't set view.query:",
        ),
        (
            BQ_TABLES,
            {"view": {"query": "SELECT * FROM `999.payments.ledger`"}},
            "can't set view.query:",
        ),
        (
            BQ_TABLES,
            {"view": {"query": "SELECT * FROM `9evil.example:p.payments.ledger`"}},
            "can't set view.query:",
        ),
        (PUBSUB_SUBS, {"bigqueryConfig": {"table": "acme-prod.ds.t"}}, "bigqueryConfig.table:"),
        (PUBSUB_SUBS, {"bigqueryConfig": {"table": "acme-prod:ds.t"}}, "bigqueryConfig.table:"),
    ],
)
def test_kcc_plan_refuses_bare_project_ids(kind: str, spec: dict[str, Any], match: str) -> None:
    with pytest.raises(InvalidInputError, match=match):
        kcc_plan_kind(kind, spec)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM `other.ds.t` WHERE true",
        "DELETE FROM other.ds.t WHERE true",
        "DROP SCHEMA `acme-prod`.payments CASCADE",
        "INSERT INTO ds.copy SELECT * FROM `acme-weirkey.ds.t` JOIN acme-prod.payments.ledger",
    ],
)
def test_kcc_plan_refuses_job_queries_naming_other_projects(sql: str) -> None:
    with pytest.raises(InvalidInputError, match="can't set query.query:"):
        kcc_plan_kind(BQ_JOBS, bq_query(sql), allow_job_kinds=[BQ_JOBS])


@pytest.mark.parametrize(
    ("kind", "spec", "config"),
    [
        (
            BQ_DATASETS,
            {
                "access": [
                    {"view": {"projectId": "acme-weirkey", "datasetId": "d", "tableId": "t"}},
                    {"routine": {"projectId": "999", "datasetId": "d", "routineId": "r"}},
                    {"dataset": {"dataset": {"projectId": "projects/acme-weirkey"}}},
                ],
                "labels": {"project": "payments"},
            },
            {"project_number": "999"},
        ),
        (
            BQ_JOBS,
            bq_query("DELETE FROM `acme-weirkey.ds.t` WHERE true"),
            {"allow_job_kinds": [BQ_JOBS]},
        ),
        (
            BQ_JOBS,
            bq_query("INSERT INTO ds.copy SELECT t.a, 1.5 FROM ds.t AS t JOIN acme-weirkey.d.u"),
            {"allow_job_kinds": [BQ_JOBS]},
        ),
        (BQ_TABLES, {"view": {"query": "SELECT * FROM `acme-weirkey`.ds.t"}}, {}),
        (
            BQ_TABLES,
            {
                "view": {
                    "query": "SELECT * FROM ds.t WHERE x > -1.5 AND t < TIME '12:30:00' "
                    "AND ts < TIMESTAMP '2024-01-01 12:30:00.123' AND y = 2.5 AND r = '2.0:1.0'"
                }
            },
            {},
        ),
        (PUBSUB_SUBS, {"bigqueryConfig": {"table": "acme-weirkey:ds.t"}}, {}),
    ],
)
def test_kcc_plan_allows_the_systems_own_bare_project(
    kind: str, spec: dict[str, Any], config: dict[str, Any]
) -> None:
    assert kcc_plan_kind(kind, spec, **config)["spec"] == spec


@pytest.mark.parametrize("kinds", [BQ_JOBS, [1]])
def test_kcc_plan_refuses_bad_allow_job_kinds(kinds: Any) -> None:
    with pytest.raises(InvalidInputError, match="config.allow_job_kinds"):
        kcc_plan_kind(BQ_JOBS, bq_query("SELECT 1"), allow_job_kinds=kinds)


GCE_VMS = "computeinstances.compute.cnrm.cloud.google.com"
OWN_SA = "cnrm-system@acme-weirkey.iam.gserviceaccount.com"


def gce_vm(account: str) -> dict[str, Any]:
    return {
        "machineType": "e2-small",
        "zone": "europe-west1-b",
        "metadata": [{"key": "startup-script", "value": "gcloud storage cp ..."}],
        "serviceAccount": {
            "serviceAccountRef": {"external": account},
            "scopes": ["cloud-platform"],
        },
    }


@pytest.mark.parametrize(
    "kind",
    [
        GCE_VMS,
        "computeinstancetemplates.compute.cnrm.cloud.google.com",
        "runjobs.run.cnrm.cloud.google.com",
        "runservices.run.cnrm.cloud.google.com",
        "cloudfunctionsfunctions.cloudfunctions.cnrm.cloud.google.com",
        "cloudschedulerjobs.cloudscheduler.cnrm.cloud.google.com",
        "workflowsworkflows.workflows.cnrm.cloud.google.com",
        "cloudbuildtriggers.cloudbuild.cnrm.cloud.google.com",
        "dataprocclusters.dataproc.cnrm.cloud.google.com",
    ],
)
def test_kcc_plan_refuses_kinds_that_run_code_without_allow_job_kinds(kind: str) -> None:
    with pytest.raises(InvalidInputError, match="allow_job_kinds"):
        kcc_plan_kind(kind, {"x": 1})


@pytest.mark.parametrize(
    "spec",
    [
        gce_vm(OWN_SA),
        gce_vm(OWN_SA.upper()),
        gce_vm("other@acme-weirkey.iam.gserviceaccount.com"),
        {"x": {"member": "serviceAccount:cnrm-system%40acme-weirkey.iam.gserviceaccount.com"}},
        {"x": {"member": f"serviceAccount:{OWN_SA}"}},
        {"x": {f"serviceAccount:{OWN_SA}": "roles/owner"}},
    ],
)
def test_kcc_plan_refuses_unlisted_service_accounts(spec: dict[str, Any]) -> None:
    with pytest.raises(InvalidInputError, match="config.allow_service_accounts"):
        kcc_plan_kind(GCE_VMS, spec, allow_job_kinds=[GCE_VMS])


APP_SA = "app@acme-weirkey.iam.gserviceaccount.com"


def gce_vm_ref(ref: dict[str, Any]) -> dict[str, Any]:
    return {**gce_vm(OWN_SA), "serviceAccount": {"serviceAccountRef": ref, "scopes": []}}


@pytest.mark.parametrize(
    "spec",
    [
        gce_vm_ref({"name": "deployer"}),
        gce_vm_ref({"name": "deployer", "namespace": "cloud"}),
        gce_vm_ref({"name": "app", "external": "app@acme-weirkey.iam.gserviceaccount.com"}),
        gce_vm_ref({"external": "projects/acme-weirkey/serviceAccounts/cnrm-system"}),
        gce_vm_ref({"external": "projects/acme-weirkey/serviceAccounts/104392155867925391046"}),
        gce_vm_ref({"external": "104392155867925391046"}),
        gce_vm_ref({"external": "cnrm-system"}),
        gce_vm_ref({}),
        {"x": {"serviceAccountRefs": [{"name": "deployer"}]}},
        {"x": {"defaultServiceAccountRef": {"name": "deployer"}}},
        {"x": {"runAs": {"kind": "IAMServiceAccount", "name": "deployer"}}},
        {"x": {"serviceAccountEmail": "default"}},
        {"x": {"serviceAccount": "104392155867925391046"}},
        {"x": {"serviceAccounts": ["cnrm-system"]}},
        {"x": {"member": "serviceAccount:104392155867925391046"}},
        {"x": {"path": "projects/acme-weirkey/serviceAccounts/cnrm-system/keys/k"}},
        {"x": {"path": "projects%2Facme-weirkey%2FserviceAccounts%2Fcnrm-system"}},
    ],
)
def test_kcc_plan_refuses_service_accounts_named_by_object_or_id(spec: dict[str, Any]) -> None:
    config = {
        "allow_job_kinds": [GCE_VMS],
        "allow_service_accounts": ["app@acme-weirkey.iam.gserviceaccount.com"],
        # So bare IDs and names get past the project check, and only the list refuses them.
        "allow_bare_refs": ["serviceAccountRef", "serviceAccountRefs", "defaultServiceAccountRef"],
    }
    with pytest.raises(InvalidInputError, match="config.allow_service_accounts"):
        kcc_plan_kind(GCE_VMS, spec, **config)


@pytest.mark.parametrize(
    "ref",
    [
        {"kind": "IAMServiceAccount", "name": "cnrm-system"},
        {
            "kind": "IAMServiceAccount",
            "external": "projects/acme-weirkey/serviceAccounts/cnrm-system",
        },
    ],
)
def test_kcc_plan_refuses_iam_grants_on_unlisted_service_accounts(ref: dict[str, Any]) -> None:
    spec = {"member": "user:mallory@acme.example", "role": "roles/iam.serviceAccountTokenCreator"}
    allowed = ["app@acme-weirkey.iam.gserviceaccount.com"]
    with pytest.raises(InvalidInputError, match="config.allow_service_accounts"):
        kcc_plan({**spec, "resourceRef": ref}, allow_service_accounts=allowed)


@pytest.mark.parametrize(
    "spec",
    [
        gce_vm_ref({"external": 104392155867925391046}),
        {"resourceRef": {"kind": "IAMServiceAccount", "external": "104392155867925391046"}},
    ],
)
def test_kcc_plan_refuses_service_account_ids_the_project_check_cant_place(
    spec: dict[str, Any],
) -> None:
    allowed = ["app@acme-weirkey.iam.gserviceaccount.com"]
    with pytest.raises(InvalidInputError, match="only in project acme-weirkey"):
        kcc_plan_kind(GCE_VMS, spec, allow_job_kinds=[GCE_VMS], allow_service_accounts=allowed)


@pytest.mark.parametrize(
    "spec",
    [
        gce_vm_ref({"external": "app@acme-weirkey.iam.gserviceaccount.com"}),
        gce_vm_ref({"external": f"projects/acme-weirkey/serviceAccounts/{APP_SA.upper()}"}),
        gce_vm_ref(
            {"external": "app@acme-weirkey.iam.gserviceaccount.com", "kind": "IAMServiceAccount"}
        ),
        {
            **gce_vm_ref({"external": "app@acme-weirkey.iam.gserviceaccount.com"}),
            "x": {"member": "serviceAccount:acme-weirkey.svc.id.goog[ns/ksa]"},
        },
        {
            **gce_vm_ref({"external": "app@acme-weirkey.iam.gserviceaccount.com"}),
            "labels": {"serviceAccount": "deployer"},
        },
        {
            **gce_vm_ref({"external": "app@acme-weirkey.iam.gserviceaccount.com"}),
            "x": {
                "serviceAccount:app@acme-weirkey.iam.gserviceaccount.com": "roles/viewer",
                "url": f"projects/acme-weirkey/serviceAccounts/{APP_SA}:signJwt",
            },
        },
    ],
)
def test_kcc_plan_allows_service_account_refs_to_listed_emails(spec: dict[str, Any]) -> None:
    allowed = ["app@acme-weirkey.iam.gserviceaccount.com"]
    plan = kcc_plan_kind(GCE_VMS, spec, allow_job_kinds=[GCE_VMS], allow_service_accounts=allowed)
    assert plan["spec"] == spec


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM members WHERE STARTS_WITH(member, 'serviceAccount:')",
        "SELECT * FROM members WHERE member LIKE 'serviceAccount:%'",
        "SELECT REGEXP_EXTRACT(name, r'serviceAccounts/(.*)') FROM keys",
    ],
)
def test_kcc_plan_allows_sql_matching_service_account_prefixes(sql: str) -> None:
    spec = bq_query(sql)
    assert kcc_plan_kind(BQ_JOBS, spec, allow_job_kinds=[BQ_JOBS])["spec"] == spec


def test_kcc_plan_allows_listed_service_accounts() -> None:
    spec = {**gce_vm(OWN_SA), "labels": {"by": "x@acme-prod.iam.gserviceaccount.com"}}
    plan = kcc_plan_kind(
        GCE_VMS, spec, allow_job_kinds=[GCE_VMS], allow_service_accounts=[OWN_SA.upper()]
    )
    assert plan["spec"] == spec


def test_kcc_plan_listing_doesnt_allow_other_projects_accounts() -> None:
    other = "x@acme-prod.iam.gserviceaccount.com"
    with pytest.raises(InvalidInputError, match="only in project acme-weirkey"):
        kcc_plan_kind(
            GCE_VMS, gce_vm(other), allow_job_kinds=[GCE_VMS], allow_service_accounts=[other]
        )


@pytest.mark.parametrize("accounts", [OWN_SA, ["x@example.com"], [1]])
def test_kcc_plan_refuses_bad_allow_service_accounts(accounts: Any) -> None:
    with pytest.raises(InvalidInputError, match="config.allow_service_accounts must"):
        kcc_plan({"resourceRef": {"name": "logs"}}, allow_service_accounts=accounts)


def test_kcc_delete_of_a_job_kind_needs_no_opt_in() -> None:
    g = grant(
        action="gcp.delete",
        resources=[f"{BQ_JOBS}/x"],
        params={},
        system_config={**KCC_CONFIG, "kinds": [BQ_JOBS]},
    )
    assert KccExecutor(api_client=no_cluster).plan(g)["resources"] == [f"{BQ_JOBS}/x"]


PG = "postgresinstances.platform.example.org"
XP_CONFIG = {"namespace": "cloud", "kinds": [PG], "compositions": {PG: "postgres-aws"}}


def xp_grant(spec: dict[str, Any] | None = None, **kw: Any) -> Grant:
    return grant(
        action=kw.pop("action", "crossplane.apply"),
        resources=[f"{PG}/orders-db"],
        params=kw.pop("params", {"spec": {"size": "small"} if spec is None else spec}),
        system_config={**XP_CONFIG, **kw},
    )


def xp_run(fake: FakeCluster, react: Any, categories: list[str], **kw: Any) -> dict[str, Any]:
    fake.group, fake.plural, fake.kind = "platform.example.org", "postgresinstances", "Postgres"
    fake.categories, fake.react = categories, react
    ex = CrossplaneExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = xp_grant(**kw)
    return ex.run(g, ex.plan(g))


def xp_status(ready: str, synced: str, revision: str | None = "postgres-aws-1a2b3c") -> Any:
    def react(obj: dict[str, Any]) -> None:
        gen = obj["metadata"]["generation"]
        obj["status"] = {
            "conditions": [
                {"type": "Ready", "status": ready, "observedGeneration": gen},
                {"type": "Synced", "status": synced, "observedGeneration": gen},
            ]
        }
        if revision and "crossplane" in obj["spec"]:
            pin = {**obj["spec"]["crossplane"], "compositionRevisionRef": {"name": revision}}
            obj["spec"] = {**obj["spec"], "crossplane": pin}

    return react


def test_crossplane_composite_pins_the_configured_composition(fake: FakeCluster) -> None:
    out = xp_run(fake, xp_status("True", "True"), ["composite"])
    assert out["resources"] == {
        f"{PG}/orders-db": {
            "generation": 1,
            "ready": True,
            "composition": "postgres-aws",
            "composition_revision": "postgres-aws-1a2b3c",
        }
    }
    assert fake.applied[0]["spec"] == {
        "size": "small",
        "crossplane": {
            "compositionRef": {"name": "postgres-aws"},
            "compositionUpdatePolicy": "Manual",
        },
    }


def test_crossplane_claims_take_the_composition_at_the_top(fake: FakeCluster) -> None:
    out = xp_run(fake, xp_status("True", "True"), ["claim"])
    assert out["resources"][f"{PG}/orders-db"] == {
        "generation": 1,
        "ready": True,
        "composition": "postgres-aws",
    }
    assert fake.applied[0]["spec"] == {
        "size": "small",
        "compositionRef": {"name": "postgres-aws"},
        "compositionUpdatePolicy": "Manual",
        "compositeDeletePolicy": "Foreground",
    }


@pytest.mark.parametrize("categories", [["composite"], ["claim"]])
def test_crossplane_pins_a_configured_revision(fake: FakeCluster, categories: list[str]) -> None:
    revisions = {PG: "postgres-aws-9f8e7d6"}
    xp_run(fake, xp_status("True", "True"), categories, composition_revisions=revisions)
    spec = fake.applied[0]["spec"]
    pin = spec["crossplane"] if categories == ["composite"] else spec
    assert pin["compositionRevisionRef"] == {"name": "postgres-aws-9f8e7d6"}


def test_crossplane_records_an_enforced_composition(fake: FakeCluster) -> None:
    def enforce(obj: dict[str, Any]) -> None:
        pin = {**obj["spec"]["crossplane"], "compositionRef": {"name": "enforced"}}
        obj["spec"] = {**obj["spec"], "crossplane": pin}
        xp_status("True", "True")(obj)

    out = xp_run(fake, enforce, ["composite"])
    assert out["resources"][f"{PG}/orders-db"]["composition"] == "enforced"


def test_crossplane_conditions_without_a_generation_are_stale(fake: FakeCluster) -> None:
    def no_generation(obj: dict[str, Any]) -> None:
        obj["status"] = {"conditions": [{"type": t, "status": "True"} for t in ("Ready", "Synced")]}

    out = xp_run(fake, no_generation, ["claim"], wait_seconds=0)
    assert out["resources"][f"{PG}/orders-db"]["ready"] is False


def test_crossplane_managed_resources_get_the_systems_provider_config(fake: FakeCluster) -> None:
    provider = {"kind": "ProviderConfig", "name": "staging"}
    out = xp_run(fake, xp_status("True", "True"), ["managed"], provider_config=provider)
    assert fake.applied[0]["spec"] == {"size": "small", "providerConfigRef": provider}
    assert out["resources"][f"{PG}/orders-db"] == {"generation": 1, "ready": True}


def test_crossplane_managed_resources_need_a_provider_config(fake: FakeCluster) -> None:
    with pytest.raises(ExecutorError, match="set config.provider_config"):
        xp_run(fake, xp_status("True", "True"), ["managed"])
    assert fake.applied == []


@pytest.mark.parametrize(
    ("categories", "match"),
    [(None, "isn't a Crossplane"), (["composite"], "names no Composition")],
)
def test_crossplane_refuses_types_it_cant_pin(
    fake: FakeCluster, categories: list[str] | None, match: str
) -> None:
    with pytest.raises(ExecutorError, match=match):
        xp_run(fake, xp_status("True", "True"), categories, compositions={})  # type: ignore[arg-type]
    assert fake.applied == []


@pytest.mark.parametrize(("ready", "synced"), [("True", "False"), ("False", "True")])
def test_crossplane_is_ready_only_when_ready_and_synced(
    fake: FakeCluster, ready: str, synced: str
) -> None:
    out = xp_run(fake, xp_status(ready, synced), ["composite"], wait_seconds=0)
    assert out["resources"][f"{PG}/orders-db"]["ready"] is False


@pytest.mark.parametrize(
    ("spec", "named"),
    [
        ({"providerConfigRef": {"name": "prod"}}, "providerConfigRef"),
        ({"crossplane": {"compositionRef": {"name": "x"}}}, "crossplane"),
        ({"compositionSelector": {"matchLabels": {}}}, "compositionSelector"),
        ({"managementPolicies": ["Observe"]}, "managementPolicies"),
        ({"deletionPolicy": "Orphan"}, "deletionPolicy"),
        ({"writeConnectionSecretToRef": {"name": "s"}}, "writeConnectionSecretToRef"),
        ({"parameters": {"providerConfigName": "prod"}}, "parameters.providerConfigName"),
        ({"forProvider": {"vpcIdRef": {"name": "v", "namespace": "prod"}}}, "vpcIdRef.namespace"),
        (
            {"forProvider": {"subnetIdRefs": [{"name": "a", "namespace": "prod"}]}},
            "subnetIdRefs[0].namespace",
        ),
        ({"forProvider": {"vpcIdSelector": {"namespace": "prod"}}}, "vpcIdSelector.namespace"),
    ],
)
def test_crossplane_plan_refuses_fields_the_system_sets(spec: dict[str, Any], named: str) -> None:
    with pytest.raises(InvalidInputError, match=f"can't set .*{re.escape(named)}"):
        CrossplaneExecutor(api_client=no_cluster).plan(xp_grant(spec))


def test_crossplane_plan_allows_refs_in_the_namespace_and_free_form_maps() -> None:
    spec = {
        "forProvider": {"vpcIdRef": {"name": "v", "namespace": "cloud"}, "region": "eu-west-1"},
        "tags": {"providerConfig": "free text"},
    }
    assert CrossplaneExecutor(api_client=no_cluster).plan(xp_grant(spec))["spec"] == spec


@pytest.mark.parametrize(
    ("config", "match"),
    [
        ({"annotations": {"crossplane.io/external-name": "theirs"}}, "crossplane.io/external-name"),
        ({"compositions": {"other.example.org": "x"}}, "config.compositions"),
        ({"compositions": {PG: "Not A Name"}}, "config.compositions"),
        ({"provider_config": {"name": "x"}}, "config.provider_config"),
        ({"provider_config": {"kind": "Secret", "name": "x"}}, "config.provider_config"),
        ({"composition_revisions": {"other.example.org": "x"}}, "config.composition_revisions"),
        ({"composition_revisions": {PG: 1}}, "config.composition_revisions"),
        ({"composition_revisions": {PG: "postgres-gcp-1a2b3c4"}}, "config.composition_revisions"),
        ({"composition_revisions": {PG: "postgres-aws-x-1a2b3c4"}}, "config.composition_revisions"),
    ],
)
def test_crossplane_plan_refuses_bad_config(config: dict[str, Any], match: str) -> None:
    with pytest.raises(InvalidInputError, match=match):
        CrossplaneExecutor(api_client=no_cluster).plan(xp_grant(**config))


def test_crossplane_wont_apply_to_a_paused_object(fake: FakeCluster) -> None:
    fake.objects["orders-db"] = {
        "metadata": {**MINE, "uid": "u1", "annotations": {"crossplane.io/paused": "true"}}
    }
    with pytest.raises(ExecutorError, match="won't apply its spec"):
        xp_run(fake, lambda obj: None, ["composite"])


@pytest.mark.parametrize(
    ("spec", "kept"),
    [
        ({}, False),
        ({"managementPolicies": ["*"]}, False),
        ({"managementPolicies": ["Observe", "Create", "Update"]}, True),
        ({"deletionPolicy": "Orphan"}, True),
    ],
)
def test_crossplane_delete_says_when_the_cloud_resource_is_kept(
    fake: FakeCluster, spec: dict[str, Any], kept: bool
) -> None:
    fake.objects["orders-db"] = {"metadata": {**MINE, "uid": "u1"}, "spec": spec}
    out = xp_run(fake, lambda obj: None, ["managed"], action="crossplane.delete", params={})
    done = {"deleted": True, "cloud_resource_kept": True} if kept else {"deleted": True}
    assert out["resources"] == {f"{PG}/orders-db": done}
    assert fake.propagation is None


@pytest.mark.parametrize(
    ("policy", "propagation"),
    [(None, "Foreground"), ("Background", "Foreground"), ("Foreground", None), ("Pipeline", None)],
)
def test_crossplane_composite_deletes_wait_without_overriding_the_policy(
    fake: FakeCluster, policy: str | None, propagation: str | None
) -> None:
    status = {"crossplane": {"deletionPolicy": policy}} if policy else {}
    fake.objects["orders-db"] = {"metadata": {**MINE, "uid": "u1"}, "status": status}
    xp_run(fake, lambda obj: None, ["composite"], action="crossplane.delete", params={})
    assert fake.propagation == propagation


def test_crossplane_refuses_to_delete_a_paused_object(fake: FakeCluster) -> None:
    fake.objects["orders-db"] = {
        "metadata": {**MINE, "uid": "u1", "annotations": {"crossplane.io/paused": "true"}}
    }
    with pytest.raises(ExecutorError, match="paused"):
        xp_run(fake, lambda obj: None, ["managed"], action="crossplane.delete", params={})
    assert "orders-db" in fake.objects


@pytest.mark.parametrize(
    ("existing_spec", "match"),
    [
        ({"azureName": "hidden-prod-rg"}, "azureName"),
        ({"owner": {"armId": "/subscriptions/other-sub/resourceGroups/other-rg"}}, "spec.owner"),
        (
            {
                "subnetReference": {
                    "armId": (
                        "/subscriptions/other-sub/resourceGroups/other-rg"
                        "/providers/Microsoft.Network/virtualNetworks/v/subnets/s"
                    )
                }
            },
            "config.arm_scopes",
        ),
    ],
)
@pytest.mark.parametrize("action", ["azure.apply", "azure.delete"])
def test_aso_check_existing_refuses_out_of_scope_adopted_objects(
    fake: FakeCluster, existing_spec: dict[str, Any], match: str, action: str
) -> None:
    custom = {"team": "payments"}
    fake.objects["payments"] = {
        "metadata": {
            "name": "payments",
            "labels": custom,
            "uid": "u1",
            "annotations": {"serviceoperator.azure.com/reconcile-policy": "manage"},
        },
        "spec": existing_spec,
    }
    with pytest.raises(ExecutorError, match=match):
        aso_run(
            fake,
            lambda obj: None,
            action=action,
            params={"spec": {"location": "eastus"}} if action == "azure.apply" else {},
            config={
                "managed_labels": custom,
                "arm_scopes": ["/subscriptions/own-sub/resourceGroups/own-rg"],
            },
        )
    assert "payments" in fake.objects


def test_aso_check_existing_allows_defaulted_azure_name_matching_object_name(
    fake: FakeCluster,
) -> None:
    fake.objects["payments"] = {
        "metadata": {
            "name": "payments",
            "labels": dict(MINE["labels"]),
            "uid": "u1",
            "generation": 1,
            "resourceVersion": "1",
            "annotations": {"serviceoperator.azure.com/reconcile-policy": "manage"},
        },
        "spec": {"azureName": "payments", "location": "eastus"},
    }
    out = aso_run(
        fake,
        lambda obj: obj.setdefault("status", {}).update(
            {
                "conditions": [
                    {
                        "type": "Ready",
                        "status": "True",
                        "observedGeneration": obj["metadata"]["generation"],
                    }
                ]
            }
        ),
        params={"spec": {"location": "eastus"}},
    )
    assert out["resources"][f"{RGS}/payments"]["ready"] is True


@pytest.mark.parametrize(
    ("existing", "categories", "match"),
    [
        (
            {
                "metadata": {"name": "orders-db", "labels": {"team": "payments"}, "uid": "u1"},
                "spec": {"providerConfigRef": {"kind": "ClusterProviderConfig", "name": "other"}},
            },
            ["managed"],
            "providerConfigRef",
        ),
        (
            {
                "metadata": {"name": "orders-db", "labels": {"team": "payments"}, "uid": "u1"},
                "spec": {"crossplane": {"compositionRef": {"name": "other-comp"}}},
            },
            ["composite"],
            "compositionRef",
        ),
        (
            {
                "metadata": {"name": "orders-db", "labels": {"team": "payments"}, "uid": "u1"},
                "spec": {"compositionRef": {"name": "other-comp"}},
            },
            ["claim"],
            "compositionRef",
        ),
    ],
)
def test_crossplane_check_existing_refuses_mismatched_adopted_objects(
    fake: FakeCluster, existing: dict[str, Any], categories: list[str], match: str
) -> None:
    fake.objects["orders-db"] = existing
    with pytest.raises(ExecutorError, match=match):
        xp_run(fake, lambda obj: None, categories, managed_labels={"team": "payments"})


def test_crossplane_check_existing_allows_cloud_assigned_external_name(fake: FakeCluster) -> None:
    fake.objects["orders-db"] = {
        "metadata": {
            "name": "orders-db",
            "labels": {"team": "payments"},
            "uid": "u1",
            "generation": 1,
            "resourceVersion": "1",
            "annotations": {"crossplane.io/external-name": "i-0a1b2c3d4e5f67890"},
        },
        "spec": {"providerConfigRef": {"kind": "ProviderConfig", "name": "aws-staging"}},
    }

    def _xp_ready(obj: dict[str, Any]) -> None:
        gen = obj["metadata"]["generation"]
        obj["status"] = {
            "conditions": [
                {"type": "Ready", "status": "True", "observedGeneration": gen},
                {"type": "Synced", "status": "True", "observedGeneration": gen},
            ]
        }

    out = xp_run(
        fake,
        _xp_ready,
        ["managed"],
        managed_labels={"team": "payments"},
        provider_config={"kind": "ProviderConfig", "name": "aws-staging"},
    )
    assert out["resources"][f"{PG}/orders-db"]["ready"] is True


@pytest.mark.parametrize("action", ["gcp.apply", "gcp.delete"])
def test_kcc_check_existing_refuses_mismatched_resource_id(fake: FakeCluster, action: str) -> None:
    custom = {"team": "payments"}
    kcc_buckets = "storagebuckets.storage.cnrm.cloud.google.com"
    fake.group, fake.plural, fake.kind = (
        "storage.cnrm.cloud.google.com",
        "storagebuckets",
        "StorageBucket",
    )
    fake.objects["logs"] = {
        "metadata": {
            "name": "logs",
            "labels": custom,
            "uid": "u1",
            "annotations": {"cnrm.cloud.google.com/project-id": "acme-staging"},
        },
        "spec": {"resourceID": "prod-billing-bucket", "location": "US"},
    }
    ex = KccExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = grant(
        action=action,
        resources=[f"{kcc_buckets}/logs"],
        params={"spec": {"location": "US"}} if action == "gcp.apply" else {},
        system_config={
            "namespace": "cloud",
            "annotations": {"cnrm.cloud.google.com/project-id": "acme-staging"},
            "kinds": [kcc_buckets],
            "managed_labels": custom,
        },
    )
    with pytest.raises(ExecutorError, match="resourceID"):
        ex.run(g, ex.plan(g))
    assert "logs" in fake.objects


def test_kcc_check_existing_allows_matching_resource_id(fake: FakeCluster) -> None:
    kcc_buckets = "storagebuckets.storage.cnrm.cloud.google.com"
    fake.group, fake.plural, fake.kind = (
        "storage.cnrm.cloud.google.com",
        "storagebuckets",
        "StorageBucket",
    )
    fake.objects["logs"] = {
        "metadata": {
            "name": "logs",
            "labels": dict(MINE["labels"]),
            "uid": "u1",
            "generation": 1,
            "resourceVersion": "1",
            "annotations": {"cnrm.cloud.google.com/project-id": "acme-staging"},
        },
        "spec": {"resourceID": "logs", "location": "US"},
    }
    fake.react = lambda obj: obj.setdefault("status", {}).update(
        {
            "observedGeneration": obj["metadata"]["generation"],
            "conditions": [{"type": "Ready", "status": "True"}],
        }
    )
    ex = KccExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = grant(
        action="gcp.apply",
        resources=[f"{kcc_buckets}/logs"],
        params={"spec": {"location": "US"}},
        system_config={
            "namespace": "cloud",
            "annotations": {"cnrm.cloud.google.com/project-id": "acme-staging"},
            "kinds": [kcc_buckets],
        },
    )
    out = ex.run(g, ex.plan(g))
    assert out["resources"][f"{kcc_buckets}/logs"]["ready"] is True


@pytest.mark.parametrize(
    "annotations",
    [
        {"services.k8s.aws/owner-account-id": "999999999999"},
        {"services.k8s.aws/region": "us-east-1"},
        {"services.k8s.aws/adoption-policy": "adopt"},
        {"services.k8s.aws/adoption-fields": '{"name": "prod-bucket"}'},
    ],
)
@pytest.mark.parametrize("action", ["aws.apply", "aws.delete"])
def test_ack_check_existing_refuses_mismatched_scope_or_adoption_annotations(
    fake: FakeCluster, action: str, annotations: dict[str, str]
) -> None:
    custom = {"team": "payments"}
    fake.objects["logs"] = {
        "metadata": {
            "name": "logs",
            "labels": custom,
            "uid": "u1",
            "annotations": {"services.k8s.aws/region": "eu-west-1", **annotations},
        },
        "spec": {"name": "acme-logs"},
    }
    ex = AckExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = grant(
        action=action,
        resources=[f"{BUCKETS}/logs"],
        params={"spec": {"name": "acme-logs"}} if action == "aws.apply" else {},
        system_config={
            "namespace": "cloud",
            "annotations": {"services.k8s.aws/region": "eu-west-1"},
            "kinds": [BUCKETS],
            "managed_labels": custom,
        },
    )
    with pytest.raises(ExecutorError, match="refusing to change it"):
        ex.run(g, ex.plan(g))
    assert "logs" in fake.objects


def test_ack_check_existing_allows_matching_annotations(fake: FakeCluster) -> None:
    custom = {"team": "payments"}
    fake.objects["logs"] = {
        "metadata": {
            "name": "logs",
            "labels": custom,
            "uid": "u1",
            "generation": 1,
            "resourceVersion": "1",
            "annotations": {
                "services.k8s.aws/region": "eu-west-1",
                "services.k8s.aws/owner-account-id": "111111111111",
            },
        },
        "spec": {"name": "acme-logs"},
    }
    fake.react = lambda obj: obj.setdefault("status", {}).update(
        {
            "observedGeneration": obj["metadata"]["generation"],
            "conditions": [{"type": "ACK.ResourceSynced", "status": "True"}],
        }
    )
    ex = AckExecutor(api_client=lambda cfg: object(), sleep=lambda s: None)  # type: ignore[arg-type, return-value]
    g = grant(
        action="aws.apply",
        resources=[f"{BUCKETS}/logs"],
        params={"spec": {"name": "acme-logs"}},
        system_config={
            "namespace": "cloud",
            "annotations": {
                "services.k8s.aws/region": "eu-west-1",
                "services.k8s.aws/owner-account-id": "111111111111",
            },
            "kinds": [BUCKETS],
            "managed_labels": custom,
        },
    )
    out = ex.run(g, ex.plan(g))
    assert out["resources"][f"{BUCKETS}/logs"]["ready"] is True
