import base64
import gzip
import json
import re
import zlib
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from kubernetes import client
from kubernetes.client.exceptions import ApiException

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import TerraformExecutor
from weirkey_server.terraform.flux import Flux, plan_id

CONFIG = {
    "runner": "flux",
    "namespace": "flux-system",
    "terraform": "pay",
    "workspace": "live/pay",
}
REVISION = "main@sha1:b8e362c206e3d0cbb7ed22ced771a0056455a2fb"
PLAN = "plan-main-b8e362c206"


def change(address: str, *actions: str) -> dict[str, Any]:
    return {"address": address, "change": {"actions": list(actions)}}


class FakeTofu:
    """The Kubernetes API with the Tofu Controller reconciling one Terraform object."""

    def __init__(self) -> None:
        self.objects, self.core = self, self
        self.rv = 1
        self.spec: dict[str, Any] = {
            "path": "./live/pay",
            "storeReadablePlan": "json",
            "sourceRef": {"kind": "GitRepository", "name": "infra"},
        }
        self.status: dict[str, Any] = {"plan": {}, "conditions": []}
        self.planned = [change("aws_s3_bucket.logs", "create")]
        self.revision = REVISION
        self.handles = True  # the controller reconciles when asked
        self.apply_fails = False
        self.applies = True
        self.drops_pending = False  # with applies False: drop the plan, else apply on
        self.clock = 0
        self.conflicts = 0
        self.replan_on_conflict: list[dict[str, Any]] | None = None
        self.error: ApiException | None = None
        self.secret_plan: str | None = None
        self.annotations: dict[str, str] = {}
        self.patches: list[dict[str, Any]] = []
        self.chunked = False
        self.tfplan: bytes | None = None
        self.reconcile_fails: str | None = None
        self.drift_free = False  # the controller only checked for drift
        self.fail_after_approval: Exception | None = None  # reads fail once approved
        self.approval_error: Exception | None = None

    def _obj(self) -> dict[str, Any]:
        return {
            "metadata": {
                "name": "pay",
                "namespace": "flux-system",
                "resourceVersion": str(self.rv),
                "annotations": dict(self.annotations),
            },
            "spec": dict(self.spec),
            "status": json.loads(json.dumps(self.status)),
        }

    def get_namespaced_custom_object(self, group, version, ns, plural, name, **kw):  # type: ignore[no-untyped-def]
        assert (group, version, ns, plural, name) == (
            "infra.contrib.fluxcd.io",
            "v1alpha2",
            "flux-system",
            "terraforms",
            "pay",
        )
        if self.error:
            raise self.error
        if self.fail_after_approval and self.spec.get("approvePlan"):
            raise self.fail_after_approval
        return self._obj()

    def _condition(self, kind: str, status: str, reason: str, message: str = "") -> None:
        old = [c for c in self.status["conditions"] if c["type"] == kind]
        if old and old[0]["status"] == status and "lastTransitionTime" in old[0]:
            moved = old[0]["lastTransitionTime"]
        else:
            self.clock += 1
            moved = f"2026-12-12T00:00:{self.clock:02}Z"
        conds = [c for c in self.status["conditions"] if c["type"] != kind]
        conds.append(
            {
                "type": kind,
                "status": status,
                "reason": reason,
                "message": message,
                "lastTransitionTime": moved,
            }
        )
        self.status["conditions"] = conds

    def _plan(self) -> None:
        self.status["lastPlannedRevision"] = self.revision
        if self.planned:
            self.status["plan"]["pending"] = plan_id(self.revision)
            self._condition("Plan", "True", "TerraformPlannedWithChanges")
            self._condition("Ready", "Unknown", "TerraformPlannedWithChanges", "Plan generated")
        else:
            self.status["plan"].pop("pending", None)
            self._condition("Plan", "False", "TerraformPlannedNoChanges")
            self._condition("Ready", "True", "TerraformPlannedNoChanges")

    def patch_namespaced_custom_object(self, group, version, ns, plural, name, body, **kw):  # type: ignore[no-untyped-def]
        self.patches.append(body)
        if self.approval_error and body.get("spec", {}).get("approvePlan"):
            if (
                not isinstance(self.approval_error, ApiException)
                or self.approval_error.status >= 500
            ):
                self.spec["approvePlan"] = body["spec"]["approvePlan"]  # applied; the reply failed
            raise self.approval_error
        rv = body.get("metadata", {}).get("resourceVersion")
        if rv is not None and rv != str(self.rv):
            raise ApiException(status=409, reason="Conflict")
        if self.conflicts and body.get("spec", {}).get("approvePlan"):
            self.conflicts -= 1
            if self.replan_on_conflict is not None:
                self.planned = self.replan_on_conflict
                self.revision = "main@sha1:0000000000aaaaaaaaaa"
                self._plan()
            self.rv += 1
            raise ApiException(status=409, reason="Conflict")
        self.rv += 1
        annotations = body.get("metadata", {}).get("annotations", {})
        self.annotations.update(annotations)
        for key, value in body.get("spec", {}).items():
            if value is None:
                self.spec.pop(key, None)  # merge patch
            else:
                self.spec[key] = value
        if "reconcile.fluxcd.io/requestedAt" in annotations and self.handles:
            if self.reconcile_fails:
                self._condition("Ready", "False", "ArtifactFailed", self.reconcile_fails)
            elif self.drift_free:
                self._condition("Ready", "True", "NoDrift", "No drift")
            else:
                self._plan()
            self.status["lastHandledReconcileAt"] = annotations["reconcile.fluxcd.io/requestedAt"]
        pending = self.status["plan"].get("pending")
        approved = bool(pending) and self.spec.get("approvePlan") == pending
        if approved and not self.applies:
            if self.drops_pending:
                self.status["plan"].pop("pending")
            else:
                self._condition("Ready", "Unknown", "Progressing", "Applying")
                self._condition("Apply", "Unknown", "Progressing", "Apply started")
        if approved and self.applies:
            if self.apply_fails:
                self._condition("Apply", "False", "TerraformAppliedFail", "AccessDenied: s3")
                self._condition("Ready", "False", "TFExecApplyFailed", "AccessDenied: s3")
                self.status["plan"].pop("pending")
            else:
                self._condition("Apply", "Unknown", "Progressing", "Apply started")
                self.status["plan"] = {"lastApplied": pending}
                self.status["lastAppliedRevision"] = self.revision
                self._condition("Apply", "True", "TerraformAppliedSucceed")
        return self._obj()

    def read_namespaced_secret(self, name, ns, **kw):  # type: ignore[no-untyped-def]
        if name != "tfplan-default-pay.json":
            raise ApiException(status=404, reason="Not Found")
        doc = {"format_version": "1.2", "resource_changes": self.planned}
        annotations = {
            "encoding": "gzip",
            "savedPlan": self.secret_plan or self.status["plan"].get("pending", ""),
        }
        if self.chunked:
            annotations["infra.contrib.fluxcd.io/plan-chunk"] = "0"
        tfplan = self.tfplan if self.tfplan is not None else gzip.compress(json.dumps(doc).encode())
        data = base64.b64encode(tfplan).decode()
        return client.V1Secret(
            metadata=client.V1ObjectMeta(name=name, annotations=annotations),
            data={"tfplan": data},
        )


@pytest.fixture
def tofu() -> FakeTofu:
    return FakeTofu()


def run(
    tofu: FakeTofu,
    action: str = "terraform.apply",
    resources: list[str] | None = None,
    config: dict[str, Any] | None = None,
    window: timedelta = timedelta(minutes=10),
    cancelled: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    scope = {"action": action, "resources": resources or ["aws_s3_bucket.logs"]}
    g = Grant("r1", "infra", {**CONFIG, **(config or {})}, scope, utcnow() + window, cancelled)
    ex = TerraformExecutor({"flux": Flux(None, api=lambda plan: tofu, sleep=lambda s: None)})
    return ex.run(g, ex.plan(g))


def test_plan_ids_match_the_controller() -> None:
    assert plan_id(REVISION) == PLAN
    assert plan_id("main/b8e362c206e3d0cbb7ed22ced771a0056455a2fb") == PLAN
    assert plan_id("v1.0.0@sha256:0123456789abcdef") == "plan-v1.0.0-0123456789"


def test_approves_a_matching_plan(tofu: FakeTofu) -> None:
    result = run(tofu)
    assert result["applied"] is True
    assert result["plan"] == PLAN and result["revision"] == REVISION
    assert result["changes"] == [{"address": "aws_s3_bucket.logs", "actions": ["create"]}]
    approve = tofu.patches[-2]
    assert approve["spec"]["approvePlan"] == PLAN
    assert approve["metadata"]["resourceVersion"]  # only the plan that was checked
    assert "approvePlan" not in tofu.spec  # withdrawn once applied


def test_withdraws_an_earlier_approval_before_planning(tofu: FakeTofu) -> None:
    tofu.spec["approvePlan"] = PLAN
    result = run(tofu, action="terraform.plan")
    assert result["plan"] == PLAN
    assert tofu.patches[0]["spec"] == {"approvePlan": None}
    assert "approvePlan" not in tofu.spec


def test_no_drift_means_no_changes(tofu: FakeTofu) -> None:
    tofu.status["conditions"] = [
        {"type": "Plan", "status": "True", "reason": "TerraformPlannedWithChanges"}
    ]
    tofu.drift_free = True
    assert run(tofu)["changes"] == []


def test_failed_reconcile_is_not_no_changes(tofu: FakeTofu) -> None:
    tofu.status["conditions"] = [
        {"type": "Plan", "status": "False", "reason": "TerraformPlannedNoChanges"}
    ]
    tofu.reconcile_fails = "artifact not found"
    with pytest.raises(ExecutorError, match="no pending plan .*artifact not found"):
        run(tofu)


def test_refuses_a_plan_outside_the_approval(tofu: FakeTofu) -> None:
    tofu.planned.append(change("aws_iam_role.admin", "create"))
    with pytest.raises(ExecutorError, match="outside the approval: aws_iam_role.admin"):
        run(tofu)
    assert "approvePlan" not in tofu.spec


def test_refuses_deletes_on_apply(tofu: FakeTofu) -> None:
    tofu.planned = [change("aws_s3_bucket.logs", "delete", "create")]
    with pytest.raises(ExecutorError, match="may not make these changes"):
        run(tofu)
    assert "approvePlan" not in tofu.spec


def test_plan_only_never_approves(tofu: FakeTofu) -> None:
    result = run(tofu, action="terraform.plan")
    assert result["applied"] is False and result["plan"] == PLAN
    assert "approvePlan" not in tofu.spec


def test_no_changes(tofu: FakeTofu) -> None:
    tofu.planned = []
    assert run(tofu) == {"terraform": "Terraform flux-system/pay", "applied": False, "changes": []}


def test_failed_apply_reports_the_controller(tofu: FakeTofu) -> None:
    tofu.apply_fails = True
    with pytest.raises(ExecutorError, match="AccessDenied"):
        run(tofu)
    assert "approvePlan" not in tofu.spec


@pytest.fixture
def short_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("weirkey_server.terraform.flux.RUN_GRACE", timedelta(0))
    monkeypatch.setattr("weirkey_server.terraform.flux.MARGIN", timedelta(minutes=20))


def assert_unknown(tofu: FakeTofu, why: str) -> str:
    with pytest.raises(ExecutorError) as err:
        run(tofu)
    detail = str(err.value.detail)
    assert detail.startswith(f"outcome unknown: {why}") and "secret-ish" not in detail
    assert "approval was withdrawn" in detail
    assert detail.endswith(f"check Terraform flux-system/pay. {APPROVED}")
    assert tofu.patches[-1] == {"spec": {"approvePlan": None}}
    assert "approvePlan" not in tofu.spec  # no later plan at this revision can reuse it
    return detail


STOPPED = "Weirkey stopped watching before the apply ended"
APPROVED = (
    f"The approved plan was {PLAN} at revision {REVISION}, with changes: "
    "aws_s3_bucket.logs (create)"
)


@pytest.mark.usefixtures("short_watch")
def test_still_applying(tofu: FakeTofu) -> None:
    tofu.applies = False
    assert_unknown(tofu, STOPPED)


def test_cancel_before_approval_approves_nothing(tofu: FakeTofu) -> None:
    with pytest.raises(ExecutorError, match="cancelled before Weirkey approved"):
        run(tofu, cancelled=lambda: True)
    assert all(p["spec"].get("approvePlan") is None for p in tofu.patches)
    assert "approvePlan" not in tofu.spec


def test_failed_cancel_check_approves_nothing(tofu: FakeTofu) -> None:
    def broken() -> bool:
        raise RuntimeError("database unavailable")

    with pytest.raises(RuntimeError):
        run(tofu, cancelled=broken)
    assert all(p["spec"].get("approvePlan") is None for p in tofu.patches)
    assert "approvePlan" not in tofu.spec


def test_window_ending_during_cancel_check_approves_nothing(
    tofu: FakeTofu, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow_check() -> bool:
        later = utcnow() + timedelta(hours=1)
        monkeypatch.setattr("weirkey_server.terraform.flux.utcnow", lambda: later)
        return False

    with pytest.raises(ExecutorError, match="window ended before Weirkey finished"):
        run(tofu, cancelled=slow_check)
    assert all(p["spec"].get("approvePlan") is None for p in tofu.patches)
    assert "approvePlan" not in tofu.spec


@pytest.mark.usefixtures("short_watch")
def test_earlier_apply_of_the_revision_is_not_this_one(tofu: FakeTofu) -> None:
    tofu.status["plan"]["lastApplied"] = PLAN
    tofu._condition("Apply", "True", "TerraformAppliedSucceed")
    tofu.applies = False
    assert_unknown(tofu, STOPPED)


@pytest.mark.usefixtures("short_watch")
def test_dropped_plan_is_not_an_earlier_apply(tofu: FakeTofu) -> None:
    tofu.status["plan"]["lastApplied"] = PLAN
    tofu._condition("Apply", "True", "TerraformAppliedSucceed")
    tofu.applies, tofu.drops_pending = False, True
    assert_unknown(tofu, STOPPED)


@pytest.mark.usefixtures("short_watch")
def test_unknown_outcome_records_the_approved_plan(tofu: FakeTofu) -> None:
    tofu.planned = [
        change("aws_s3_bucket.logs", "create"),
        change("aws_s3_bucket.audit", "update"),
    ]
    tofu.applies = False
    with pytest.raises(ExecutorError) as err:
        run(tofu, resources=["aws_s3_bucket.logs", "aws_s3_bucket.audit"])
    assert str(err.value.detail).endswith(
        f"The approved plan was {PLAN} at revision {REVISION}, with changes: "
        "aws_s3_bucket.logs (create), aws_s3_bucket.audit (update)"
    )


def test_applies_a_revision_applied_before(tofu: FakeTofu) -> None:
    tofu.status["plan"]["lastApplied"] = PLAN
    tofu._condition("Apply", "True", "TerraformAppliedSucceed")
    assert run(tofu)["applied"] is True


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (ApiException(status=500, reason="boom"), r"(500): boom"),
        (RuntimeError("secret-ish detail"), "Kubernetes request failed: RuntimeError"),
    ],
)
def test_failed_read_after_approval_is_unknown(tofu: FakeTofu, error: Exception, why: str) -> None:
    tofu.applies = False
    tofu.fail_after_approval = error
    assert why in assert_unknown(tofu, "Weirkey stopped watching after a failed read: ")


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (ApiException(status=500, reason="boom"), "approving its plan failed (500)"),
        (TimeoutError(), "approving its plan failed (TimeoutError)"),
    ],
)
def test_failed_approval_is_unknown(tofu: FakeTofu, error: Exception, why: str) -> None:
    tofu.applies = False
    tofu.approval_error = error
    assert_unknown(tofu, why)


def test_refused_approval_approves_nothing(tofu: FakeTofu) -> None:
    tofu.approval_error = ApiException(status=403, reason="Forbidden")
    with pytest.raises(ExecutorError, match=r"refused Weirkey approving the plan of .*\(403\)"):
        run(tofu)
    assert "approvePlan" not in tofu.spec


def stuck_approval(tofu: FakeTofu, monkeypatch: pytest.MonkeyPatch) -> None:
    """Withdrawing the approval fails once it was set."""
    real = tofu.patch_namespaced_custom_object

    def patch(*args: Any, **kw: Any) -> Any:
        if args[5] == {"spec": {"approvePlan": None}} and tofu.spec.get("approvePlan"):
            raise TimeoutError
        return real(*args, **kw)

    monkeypatch.setattr(tofu, "patch_namespaced_custom_object", patch)


STUCK = (
    "Weirkey couldn't withdraw the approval, so it may still be live: remove spec.approvePlan "
    "from Terraform flux-system/pay by hand"
)


@pytest.mark.usefixtures("short_watch")
def test_unwithdrawn_approval_when_unknown(tofu: FakeTofu, monkeypatch: pytest.MonkeyPatch) -> None:
    tofu.applies = False
    stuck_approval(tofu, monkeypatch)
    with pytest.raises(ExecutorError) as err:
        run(tofu)
    assert str(err.value.detail) == (
        f"outcome unknown: {STOPPED}. {STUCK}: check Terraform flux-system/pay. {APPROVED}"
    )


def test_unwithdrawn_approval_when_failed(tofu: FakeTofu, monkeypatch: pytest.MonkeyPatch) -> None:
    tofu.apply_fails = True
    stuck_approval(tofu, monkeypatch)
    with pytest.raises(ExecutorError, match=f"AccessDenied: s3. {re.escape(STUCK)}$"):
        run(tofu)


def test_unwithdrawn_approval_when_applied(tofu: FakeTofu, monkeypatch: pytest.MonkeyPatch) -> None:
    stuck_approval(tofu, monkeypatch)
    result = run(tofu)
    assert result["applied"] is True and result["warning"] == STUCK


def test_replan_between_check_and_approve_is_checked_again(tofu: FakeTofu) -> None:
    tofu.conflicts = 1
    tofu.replan_on_conflict = [change("aws_iam_role.admin", "create")]
    with pytest.raises(ExecutorError, match="outside the approval"):
        run(tofu)
    assert "approvePlan" not in tofu.spec


def test_conflict_retries_with_the_same_plan(tofu: FakeTofu) -> None:
    tofu.conflicts = 1
    assert run(tofu)["applied"] is True


def test_window_ends_before_the_controller_plans(tofu: FakeTofu) -> None:
    tofu.handles = False
    with pytest.raises(ExecutorError, match="window ended before the Tofu Controller planned"):
        run(tofu, window=timedelta(0))
    assert "approvePlan" not in tofu.spec


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ({"approvePlan": "auto"}, "without approval"),
        ({"approvePlan": "disable"}, "only detects drift"),
        ({"force": True}, "without approval"),
        ({"storeReadablePlan": "human"}, "storeReadablePlan: json"),
        ({"storeReadablePlan": None}, "storeReadablePlan: json"),
        ({"path": "./live/other"}, "plans live/other, not the approved workspace"),
    ],
)
def test_refuses_unsafe_objects(tofu: FakeTofu, spec: dict[str, Any], match: str) -> None:
    tofu.spec.update(spec)
    with pytest.raises(ExecutorError, match=match):
        run(tofu)
    assert tofu.patches == []


def test_root_path(tofu: FakeTofu) -> None:
    tofu.spec["path"] = "./"
    assert run(tofu, config={"workspace": "."})["applied"] is True


def test_stale_json_plan(tofu: FakeTofu) -> None:
    tofu.secret_plan = "plan-main-0000000000"
    with pytest.raises(ExecutorError, match="isn't the pending plan"):
        run(tofu)
    assert "approvePlan" not in tofu.spec


def test_pending_plan_not_the_latest(tofu: FakeTofu) -> None:
    def plan() -> None:
        tofu.status["lastPlannedRevision"] = "main@sha1:1111111111aaaa"
        tofu.status["plan"]["pending"] = PLAN

    tofu._plan = plan  # type: ignore[method-assign]
    with pytest.raises(ExecutorError, match="isn't its latest plan"):
        run(tofu)


def test_chunked_plans_are_refused(tofu: FakeTofu) -> None:
    tofu.chunked = True
    with pytest.raises(ExecutorError, match="too large"):
        run(tofu)


def test_gzip_bombs_are_refused(tofu: FakeTofu) -> None:
    bomb = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    chunk = b"0" * (1 << 20)
    tofu.tfplan = b"".join([bomb.compress(b'{"a":"'), *(bomb.compress(chunk) for _ in range(200))])
    tofu.tfplan += bomb.compress(b'"}') + bomb.flush()
    with pytest.raises(ExecutorError, match="too large"):
        run(tofu)
    assert "approvePlan" not in tofu.spec


def test_oversized_plan_secrets_are_refused(tofu: FakeTofu) -> None:
    tofu.tfplan = b"{}" + b" " * (2 << 20)
    with pytest.raises(ExecutorError, match="too large"):
        run(tofu)


@pytest.mark.parametrize(
    "tfplan", [b"not gzip", gzip.compress(b"{}")[:-4], gzip.compress(b"{}") * 2]
)
def test_corrupt_gzip_plans_are_refused(tofu: FakeTofu, tfplan: bytes) -> None:
    tofu.tfplan = tfplan
    with pytest.raises(ExecutorError, match="unreadable JSON plan"):
        run(tofu)


def test_named_workspace_secret(tofu: FakeTofu) -> None:
    tofu.spec["workspace"] = "prod"
    with pytest.raises(ExecutorError, match="no JSON plan tfplan-prod-pay.json"):
        run(tofu)


@pytest.mark.parametrize(
    ("status", "match"),
    [
        (403, r"refused Weirkey reading Terraform flux-system/pay \(403\)"),
        (404, "there is no Terraform flux-system/pay"),
        (500, r"\(500\): boom"),
    ],
)
def test_api_errors(tofu: FakeTofu, status: int, match: str) -> None:
    tofu.error = ApiException(status=status, reason="boom")
    with pytest.raises(ExecutorError, match=match):
        run(tofu)


def test_connection_errors_hide_details(tofu: FakeTofu) -> None:
    def broken(plan: dict[str, Any]) -> Any:
        raise RuntimeError("secret-ish detail")

    scope = {"action": "terraform.apply", "resources": ["aws_s3_bucket.logs"]}
    g = Grant("r1", "infra", CONFIG, scope, utcnow() + timedelta(minutes=5))
    ex = TerraformExecutor({"flux": Flux(None, api=broken)})
    with pytest.raises(ExecutorError, match="RuntimeError") as err:
        ex.run(g, ex.plan(g))
    assert "secret-ish" not in str(err.value)


@pytest.mark.parametrize(
    "config",
    [
        {"namespace": None},
        {"namespace": "Flux"},
        {"terraform": None},
        {"terraform": "a/b"},
        {"workspace": "../x"},
    ],
)
def test_config_is_checked(config: dict[str, Any]) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, **config}, scope, utcnow())
    ex = TerraformExecutor({"flux": Flux(None)})
    with pytest.raises(InvalidInputError):
        ex.plan(g)
