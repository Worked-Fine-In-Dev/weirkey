"""Cloud resources through Kubernetes controllers: ACK (AWS), ASO (Azure) and Config Connector.

The controller holds the cloud credentials and turns custom resources (a `Bucket` in
`s3.services.k8s.aws`, say) into real cloud resources. Weirkey creates, updates and deletes those
custom resources itself, exactly as approved, and hands out no credentials: a token that can write
them could create anything the controller's cloud identity can.

A request names one resource type the system allows and an object name. `apply` sends the
approved spec with server-side apply; `delete` deletes the object, and the controller then deletes
the cloud resource. Weirkey only touches objects it created, so it can't take over resources
managed some other way (by GitOps, say). Annotations, which select regions, accounts or adoption
of existing cloud resources, come only from the system's config, never from a request.
"""

import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any, cast

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Credential, Grant
from weirkey_server.k8s import MANAGED_BY, NAME, TIMEOUT, KubernetesExecutor, namespace_for
from weirkey_server.models import utcnow

TYPE = re.compile(
    r"^([a-z0-9]+)\.([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)+)$"
)
FIELD_MANAGER = "weirkey"
APPLY = "application/apply-patch+yaml"
POLL_SECONDS = 5.0
DEFAULT_WAIT_SECONDS = 600
PARAMS = {"apply": {"spec", "namespace"}, "delete": {"namespace"}}
# Maps whose keys and values are free text, not fields the controller reads.
FREE_FORM = ("labels", "tags", "annotations")
# An ARM ID in free text: a GUID subscription, starting the value, a token or an ARM URL's path,
# and ending at the first character that can't be in an ARM path (see `_arm_paths` for `)`).
ARM_PATH = re.compile(
    r"(?:^|(?<=[\s\"'(\[{<=,;:])|(?<=management\.azure\.com))/subscriptions/"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:/[^\s\"'\[\]{}<>,;|\\?#]*)?",
    re.IGNORECASE,
)
log = logging.getLogger(__name__)


def parse_resource(
    ref: str, group_suffix: str, example: str = "buckets.s3.services.k8s.aws/logs"
) -> tuple[str, str, str]:
    """`<plural>.<group>/<name>`, e.g. `buckets.s3.services.k8s.aws/logs`, as its three parts."""
    kind, sep, name = ref.partition("/")
    m = TYPE.match(kind)
    if not sep or not m or not m.group(2).endswith(group_suffix) or not NAME.match(name):
        raise InvalidInputError(
            f"unsupported resource {ref!r}; use <plural>.<group>/<name> with a group ending in "
            f"{group_suffix}, e.g. {example}"
        )
    return m.group(1), m.group(2), name


def _conditions(obj: dict[str, Any]) -> dict[str, dict[str, Any]]:
    found = (obj.get("status") or {}).get("conditions") or []
    return {c["type"]: c for c in found if isinstance(c, dict) and "type" in c}


def _current(obj: dict[str, Any], cond: dict[str, Any], generation: int) -> bool:
    """Whether a condition describes this generation of the spec, not an earlier one.

    Controllers that report no observed generation at all are taken at their word.
    """
    seen = cond.get("observedGeneration", (obj.get("status") or {}).get("observedGeneration"))
    return not isinstance(seen, int) or seen >= generation


def _within(approved: Any, actual: Any) -> bool:
    """Whether every field of `approved` is still set, to the same value, in `actual`."""
    if isinstance(approved, dict):
        return isinstance(actual, dict) and all(
            k in actual and _within(v, actual[k]) for k, v in approved.items()
        )
    return bool(approved == actual)


def _refusal(exc: ApiException) -> str:
    try:
        message = json.loads(exc.body or "{}").get("message")
    except (ValueError, AttributeError):
        message = None
    return f"{exc.status} {message or exc.reason}"[:1000]


class ControllerExecutor:
    """Shared by every cloud controller; subclasses say which controller and how it reports."""

    kind: str  # the system kind, e.g. "ack"
    prefix: str  # actions are <prefix>.apply and <prefix>.delete
    group_suffix: str  # API groups the controller serves end with this
    example: str  # a resource reference, for messages
    ready_conditions: tuple[str, ...] = ("Ready",)
    # Annotation values that make the controller keep the cloud resource when the object goes.
    keeps_on_delete: dict[str, set[str]] = {}
    # Annotation values that make the controller leave the cloud resource as it is on apply.
    skips_apply: dict[str, set[str]] = {}
    # Set on every object unless the system's config sets them, so the controller's cluster-wide
    # defaults can't make the evidence wrong. Deletes refuse objects without them.
    explicit_annotations: dict[str, str] = {}

    def __init__(
        self,
        kubeconfig: str | None = None,
        api_client: Callable[[dict[str, Any]], client.ApiClient] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._k8s = KubernetesExecutor(kubeconfig, api_client)
        self._sleep = sleep

    def failure(self, conditions: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        """The condition that says the controller gave up on the current spec, if any."""
        return None

    def plan(self, grant: Grant) -> dict[str, Any]:
        action = grant.scope["action"]
        verb = action.removeprefix(f"{self.prefix}.")
        if verb not in PARAMS:
            raise InvalidInputError(f"the {self.kind} executor does not support {action}")
        params = grant.scope.get("params") or {}
        unknown = sorted(set(params) - PARAMS[verb])
        if unknown:
            # Anything an approver sees in a request must mean what it says, so nothing is ignored.
            raise InvalidInputError(f"{action} does not take params {', '.join(unknown)}")
        cfg = grant.system_config
        allowed = cfg.get("kinds")
        if not isinstance(allowed, list) or not allowed:
            raise InvalidInputError(
                f"{grant.system_name} lists no resource types; set config.kinds, "
                f'e.g. ["{self.example.partition("/")[0]}"]'
            )
        refs = sorted(set(grant.scope["resources"]))
        for ref in refs:
            plural, group, _ = parse_resource(ref, self.group_suffix, self.example)
            if f"{plural}.{group}" not in allowed:
                raise InvalidInputError(f"{plural}.{group} is not allowed on {grant.system_name}")
        annotations = cfg.get("annotations") or {}
        if not isinstance(annotations, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in annotations.items()
        ):
            raise InvalidInputError("config.annotations must map strings to strings")
        defaults = sorted(set(self.explicit_annotations) - set(annotations))
        annotations = {**self.explicit_annotations, **annotations}
        wait = cfg.get("wait_seconds", DEFAULT_WAIT_SECONDS)
        if not isinstance(wait, int) or isinstance(wait, bool) or wait < 0:
            raise InvalidInputError("config.wait_seconds must be a whole number >= 0")
        plan: dict[str, Any] = {
            "executor": self.kind,
            "mode": "run",
            "action": action,
            "namespace": namespace_for(grant),
            "system_config": {k: cfg.get(k) for k in ("context", "in_cluster")},
            "resources": refs,
            "annotations": annotations,
            "wait_seconds": wait,
        }
        if defaults:
            plan["default_annotations"] = defaults
        if verb == "apply":
            spec = params.get("spec")
            # An empty spec is allowed: CRD defaults can fill in every field.
            if len(refs) != 1 or not isinstance(spec, dict):
                raise InvalidInputError(f"{action} needs one resource and its params.spec")
            plan["spec"] = spec
        return plan

    def issue(self, grant: Grant, plan: dict[str, Any]) -> Credential:
        raise InvalidInputError(f"{self.kind} requests are run by Weirkey; use execute")

    def revoke(self, plan: dict[str, Any]) -> None:
        return  # nothing was handed out

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        api = self._k8s._client(plan)
        objects = client.CustomObjectsApi(api)
        apis = client.ApisApi(api)
        ns = plan["namespace"]
        remaining = (grant.expires_at - utcnow()).total_seconds()
        deadline = time.monotonic() + max(0.0, min(float(plan["wait_seconds"]), remaining))
        done: dict[str, Any] = {}
        for i, ref in enumerate(plan["resources"]):
            if grant.cancelled():
                # Leaves a partial change, recorded exactly; the rest was never started.
                return {
                    "namespace": ns,
                    "resources": done,
                    "cancelled": True,
                    "not_started": plan["resources"][i:],
                }
            try:
                plural, group, name = parse_resource(ref, self.group_suffix, self.example)
                version, kind = self._discover(apis, objects, group, plural)
                obj = _Object(objects, group, version, ns, plural, name)
                current = obj.get()
                if current is not None and not _ours(current):
                    raise ExecutorError(
                        f"{ref} exists and was not created by Weirkey; refusing to change it"
                    )
                if plan["action"].endswith(".apply"):
                    found = ((current or {}).get("metadata") or {}).get("annotations") or {}
                    # An object someone set to be skipped stays skipped: Weirkey won't undo it.
                    if any(
                        a.get(k) in v
                        for a in (found, plan["annotations"])
                        for k, v in self.skips_apply.items()
                    ):
                        raise ExecutorError(
                            f"{ref} is annotated so the {self.kind} controller won't apply its "
                            "spec; refusing to report a change that won't happen"
                        )
                    # A default the admin didn't configure never replaces a value someone set.
                    kept = {k: found[k] for k in plan.get("default_annotations", ()) if k in found}
                    body: dict[str, Any] = {
                        "apiVersion": f"{group}/{version}",
                        "kind": kind,
                        "metadata": {
                            "name": name,
                            "namespace": ns,
                            "labels": MANAGED_BY,
                            "annotations": {**plan["annotations"], **kept},
                        },
                        "spec": plan["spec"],
                    }
                    if current is not None:
                        # Fails if the object changed since it was checked, so a replacement
                        # Weirkey didn't create is never written.
                        body["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
                    done[ref] = self._wait_ready(obj, obj.apply(body), deadline)
                else:
                    done[ref] = self._delete(obj, current, deadline)
            except Exception as exc:
                what = f"; already changed: {', '.join(done)}" if done else ""
                if isinstance(exc, ExecutorError):
                    raise ExecutorError(f"{exc.detail}{what}") from exc
                if isinstance(exc, ApiException):
                    raise ExecutorError(
                        f"Kubernetes refused to change {ref}: {_refusal(exc)}{what}"
                    ) from exc
                raise ExecutorError(f"Kubernetes request failed: {exc}{what}") from exc
        return {"namespace": ns, "resources": done}

    def _discover(
        self, apis: client.ApisApi, objects: client.CustomObjectsApi, group: str, plural: str
    ) -> tuple[str, str]:
        groups: Any = apis.get_api_versions(_request_timeout=TIMEOUT)
        found = next((g for g in groups.groups if g.name == group), None)
        if found is None:
            raise ExecutorError(
                f"the cluster has no API group {group}; is the controller installed?"
            )
        # A type needn't be served at its group's preferred version (CRDs in one group can
        # each serve different versions), so try that first, then the others.
        preferred = found.preferred_version.version
        versions = [preferred] + [v.version for v in found.versions if v.version != preferred]
        for version in versions:
            listing: Any = objects.get_api_resources(group, version, _request_timeout=TIMEOUT)
            res = next((r for r in listing.resources if r.name == plural), None)
            if res is not None and res.namespaced:
                return version, str(res.kind)
        raise ExecutorError(f"{group} has no namespaced resource {plural}")

    def _wait_ready(
        self, obj: "_Object", applied: dict[str, Any], deadline: float
    ) -> dict[str, Any]:
        generation = applied["metadata"]["generation"]
        result: dict[str, Any] = {"generation": generation, "ready": False}
        current: dict[str, Any] | None = applied
        while True:
            if current is not None:
                conds = _conditions(current)
                failed = self.failure(conds)
                if failed and _current(current, failed, generation):
                    reason = failed.get("message") or failed.get("reason") or failed["type"]
                    raise ExecutorError(f"the {self.kind} controller could not apply it: {reason}")
                ready = [conds[t] for t in self.ready_conditions if t in conds]
                newer = current["metadata"]["generation"]
                if newer != generation and not _within(applied.get("spec"), current.get("spec")):
                    # Something else changed the approved spec; its outcome isn't this request's.
                    # (Controllers filling in defaults bump the generation but keep it.)
                    return {**result, "superseded_by_generation": newer}
                if any(
                    c.get("status") == "True" and _current(current, c, generation) for c in ready
                ):
                    result["ready"] = True
                    return result
            if time.monotonic() >= deadline:
                # The change is in; the controller is still working on it.
                return result
            self._sleep(POLL_SECONDS)
            current = obj.get()

    def _delete(
        self, obj: "_Object", current: dict[str, Any] | None, deadline: float
    ) -> dict[str, Any]:
        if current is None:
            return {"deleted": True, "already_gone": True}
        meta = current["metadata"]
        annotations = meta.get("annotations") or {}
        missing = sorted(set(self.explicit_annotations) - set(annotations))
        if missing:
            name = meta.get("name", "the object")
            raise ExecutorError(
                f"{name} has no {', '.join(missing)} annotation, so Weirkey can't tell whether "
                f"the {self.kind} controller will delete the cloud resource; set it and ask again"
            )
        kept = any(annotations.get(k) in v for k, v in self.keeps_on_delete.items())
        # Only the object that was checked is deleted, never a replacement.
        obj.delete(meta["uid"])
        # Finalizers keep the object until the controller has deleted the cloud resource.
        while obj.get() is not None:
            if time.monotonic() >= deadline:
                return {"deleted": False}
            self._sleep(POLL_SECONDS)
        # With a retain policy the controller lets the object go and leaves the cloud resource.
        return {"deleted": True, "cloud_resource_kept": True} if kept else {"deleted": True}


def _ours(obj: dict[str, Any]) -> bool:
    labels = (obj.get("metadata") or {}).get("labels") or {}
    return all(labels.get(k) == v for k, v in MANAGED_BY.items())


class _Object:
    def __init__(
        self,
        api: client.CustomObjectsApi,
        group: str,
        version: str,
        ns: str,
        plural: str,
        name: str,
    ) -> None:
        self._api, self._args = api, (group, version, ns, plural, name)

    def get(self) -> dict[str, Any] | None:
        try:
            found = cast(
                dict[str, Any],
                self._api.get_namespaced_custom_object(*self._args, _request_timeout=TIMEOUT),
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return found

    def apply(self, body: dict[str, Any]) -> dict[str, Any]:
        # The client doesn't decode replies to apply patches, so read the JSON itself.
        resp: Any = self._api.patch_namespaced_custom_object(
            *self._args,
            body,
            field_manager=FIELD_MANAGER,
            _content_type=APPLY,
            _preload_content=False,
            _request_timeout=TIMEOUT,
        )
        applied: dict[str, Any] = json.loads(resp.data)
        return applied

    def delete(self, uid: str) -> None:
        options = client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=uid))
        try:
            self._api.delete_namespaced_custom_object(
                *self._args, body=options, _request_timeout=TIMEOUT
            )
        except ApiException as exc:
            if exc.status != 404:
                raise


class AckExecutor(ControllerExecutor):
    """AWS Controllers for Kubernetes: systems of kind `ack`, actions `aws.apply`/`aws.delete`."""

    kind = "ack"
    prefix = "aws"
    group_suffix = ".services.k8s.aws"
    example = "buckets.s3.services.k8s.aws/logs"
    # Older ACK runtimes report only ACK.ResourceSynced; newer ones add Ready, which means the same.
    ready_conditions = ("Ready", "ACK.ResourceSynced")
    keeps_on_delete = {"services.k8s.aws/deletion-policy": {"retain"}}

    def failure(self, conditions: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        terminal = conditions.get("ACK.Terminal")
        return terminal if terminal and terminal.get("status") == "True" else None


class AsoExecutor(ControllerExecutor):
    """Azure Service Operator v2: systems of kind `aso`, actions `azure.apply`/`azure.delete`."""

    kind = "aso"
    prefix = "azure"
    group_suffix = ".azure.com"
    example = "resourcegroups.resources.azure.com/payments"
    keeps_on_delete = {"serviceoperator.azure.com/reconcile-policy": {"detach-on-delete", "skip"}}
    skips_apply = {"serviceoperator.azure.com/reconcile-policy": {"skip"}}
    # ASO can be configured to keep Azure resources by default; never rely on that setting.
    explicit_annotations = {"serviceoperator.azure.com/reconcile-policy": "manage"}

    def plan(self, grant: Grant) -> dict[str, Any]:
        """ASO manages, and on delete removes, whatever Azure resource a spec points at, and
        takes over one that already exists. So a spec may only point at what the approver sees:
        its owner is an object in the request's namespace, its Azure name is the object's name,
        and any other ARM ID lies in a scope the system's admin allows."""
        plan = super().plan(grant)
        spec = plan.get("spec")
        if spec is None:
            return plan
        cfg = grant.system_config
        if "azureName" in spec and cfg.get("allow_azure_name") is not True:
            raise InvalidInputError(
                f"spec can't set azureName on {grant.system_name}: the Azure name is the "
                "object's name, so approvers see it; set config.allow_azure_name to allow it"
            )
        owner = spec.get("owner")
        if owner is not None and (
            not isinstance(owner, dict)
            or "armId" in owner
            or not isinstance(owner.get("name"), str)
            or not NAME.match(owner["name"])
        ):
            raise InvalidInputError(
                'spec.owner must be {"name": ...}, an object in the request\'s namespace; '
                "an armId could point outside the system"
            )
        scopes = cfg.get("arm_scopes") or []
        if not isinstance(scopes, list) or not all(_arm_scope(s) for s in scopes):
            raise InvalidInputError(
                "config.arm_scopes must list ARM IDs, e.g. /subscriptions/<id>/resourceGroups/<rg>"
            )
        for path, arm_id in _arm_ids(spec, "spec"):
            if not any(_arm_within(arm_id, s) for s in scopes):
                raise InvalidInputError(
                    f"{path} {arm_id!r} is outside the ARM scopes {grant.system_name} allows "
                    "(config.arm_scopes)"
                )
        return plan

    def failure(self, conditions: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        # ASO keeps retrying Warning-severity errors; Error means it won't until the spec changes.
        ready = conditions.get("Ready")
        if ready and ready.get("status") == "False" and ready.get("severity") == "Error":
            return ready
        return None


def _arm_ids(node: Any, path: str, ref: bool = False) -> list[tuple[str, Any]]:
    """Every ARM ID a spec points at, with where it is: the `armId` of each resource reference
    (ASO names those fields `...Reference`, or `...References` for a list or map of them), and
    every `/subscriptions/...` path in any string. Free-form maps (tags, labels, annotations)
    mean nothing to ASO, so they are skipped."""
    found: list[tuple[str, Any]] = []
    if isinstance(node, str):
        found += [(path, m) for m in _arm_paths(node)]
    elif isinstance(node, dict):
        for k, v in node.items():
            here, low = f"{path}.{k}", k.lower()
            if low in FREE_FORM:
                continue
            if ref and k == "armId":
                found.append((here, v))
            elif low.endswith("references") and isinstance(v, dict):
                # A map of references, e.g. operator name -> reference.
                for name, r in v.items():
                    found += _arm_ids(r, f"{here}.{name}", True)
            else:
                found += _arm_ids(v, here, low.endswith(("reference", "references")))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            found += _arm_ids(v, f"{path}[{i}]", ref)
    return found


def _arm_paths(text: str) -> list[str]:
    """ARM IDs in free text. Names such as `rg(prod)` may hold parentheses, so only a trailing
    `)` without its `(`, as in `(<id>)`, is cut off."""
    found = []
    for arm_id in ARM_PATH.findall(text):
        while arm_id.endswith(")") and arm_id.count(")") > arm_id.count("("):
            arm_id = arm_id[:-1]
        found.append(arm_id)
    return found


def _arm_scope(scope: Any) -> bool:
    """Whether a configured ARM scope names at least a subscription, with no empty segments."""
    if not isinstance(scope, str):
        return False
    parts = scope.strip("/").split("/")
    return (
        scope.startswith("/")
        and len(parts) >= 2
        and parts[0].lower() == "subscriptions"
        and all(p not in ("", ".", "..") for p in parts)
    )


def _arm_within(arm_id: Any, scope: str) -> bool:
    """Whether an ARM ID is the scope or lies under it; ARM IDs are case-insensitive."""
    if not isinstance(arm_id, str):
        return False
    parts = arm_id.lower().strip("/").split("/")
    want = scope.lower().strip("/").split("/")
    return "" not in parts and "." not in parts and ".." not in parts and parts[: len(want)] == want


KCC_PROJECT = "cnrm.cloud.google.com/project-id"
KCC_OTHER_SCOPES = ("cnrm.cloud.google.com/folder-id", "cnrm.cloud.google.com/organization-id")
KCC_SCOPE_FIELDS = ("folderRef", "organizationRef")
KCC_SCOPE_KINDS = ("Folder", "Organization")
KCC_PROJECT_SEGMENT = re.compile(r"(?:^|/)projects/([^/\s]*)")
# Folders and organizations have numeric IDs; `folders/404.html` in a bucket is just a path.
KCC_FOLDER_SEGMENT = re.compile(r"(?:^|/)(?:folders|organizations)/\d+(?![^/\s])")
# Images are read-only sources, but another project's may be private; so only Google's public
# image projects, and those in a system's `config.image_projects`, may be named.
KCC_IMAGE = re.compile(r"(?:^|/)projects/([^/\s]+)/global/images/(?:family/)?[^/\s]+(?!\S)")
KCC_PUBLIC_IMAGE_PROJECTS = frozenset(
    {
        "debian-cloud",
        "ubuntu-os-cloud",
        "ubuntu-os-pro-cloud",
        "cos-cloud",
        "rhel-cloud",
        "rocky-linux-cloud",
        "centos-cloud",
        "almalinux-cloud",
        "fedora-coreos-cloud",
        "suse-cloud",
        "opensuse-cloud",
        "oracle-linux-cloud",
        "windows-cloud",
    }
)


class KccExecutor(ControllerExecutor):
    """Google Cloud Config Connector: systems of kind `kcc`, actions `gcp.apply`/`gcp.delete`."""

    kind = "kcc"
    prefix = "gcp"
    group_suffix = ".cnrm.cloud.google.com"
    example = "storagebuckets.storage.cnrm.cloud.google.com/logs"
    keeps_on_delete = {"cnrm.cloud.google.com/deletion-policy": {"abandon"}}
    # Config Connector retries most failures (UpdateFailed, DependencyNotReady); these need a
    # different spec or another resource to give way first.
    terminal_reasons = frozenset({"ManagementConflict", "DependencyInvalid"})

    def plan(self, grant: Grant) -> dict[str, Any]:
        """Each system covers exactly one Google project, which only its admin picks. Config
        Connector adopts an existing resource with the same name, so that project should hold
        nothing but what Weirkey creates."""
        plan = super().plan(grant)
        annotations = plan["annotations"]
        project = annotations.get(KCC_PROJECT)
        if not project:
            raise InvalidInputError(
                f'{grant.system_name} names no Google project; set config.annotations["'
                f'{KCC_PROJECT}"] to a project used only by Weirkey'
            )
        other = [a for a in KCC_OTHER_SCOPES if a in annotations]
        if other:
            raise InvalidInputError(
                f"config.annotations can't set {', '.join(other)}: a kcc system covers one project"
            )
        number = grant.system_config.get("project_number")
        if number is not None and not (isinstance(number, int | str) and str(number).isdigit()):
            raise InvalidInputError(
                'config.project_number must be the project\'s number, e.g. "123"'
            )
        projects = (project,) if number is None else (project, str(number))
        extra = grant.system_config.get("image_projects") or []
        if not isinstance(extra, list) or not all(
            isinstance(p, str) and p and "/" not in p for p in extra
        ):
            raise InvalidInputError("config.image_projects must list Google project IDs")
        images = KCC_PUBLIC_IMAGE_PROJECTS | set(extra)
        spec = plan.get("spec") or {}
        named = _kcc_escapes(spec, "", projects, images, plan["namespace"], ref=None)
        if named:
            raise InvalidInputError(
                f"spec can't set {', '.join(named)}: {grant.system_name} creates resources "
                f"only in project {project}"
            )
        if "resourceID" in spec and grant.system_config.get("allow_resource_id") is not True:
            # Names the cloud resource apart from the object, so a create could adopt any of them.
            raise InvalidInputError(
                f"spec can't set resourceID on {grant.system_name}: the cloud name is the "
                "object's name, so approvers see it; set config.allow_resource_id to allow it"
            )
        return plan

    def failure(self, conditions: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        ready = conditions.get("Ready")
        if (
            ready
            and ready.get("status") == "False"
            and ready.get("reason") in self.terminal_reasons
        ):
            return ready
        return None


def _kcc_escapes(
    node: Any,
    path: str,
    projects: tuple[str, ...],
    images: frozenset[str],
    ns: str,
    ref: str | None,
) -> list[str]:
    """Where a spec points outside the system's project, namespace or into a folder or org.

    `ref` is the field holding `node` when that is a reference: Config Connector names every
    reference field `...Ref` or `...Refs` (`resourceRef`, `networkRefs`). Other maps, such as
    labels, are free-form, so they are skipped. Any other string naming `projects/<id>`,
    `folders/<id>` or `organizations/<id>` (a KafkaConnect secret path, say) must name this project,
    by ID or by `config.project_number`, unless it is an image from a project in `images`.
    """
    found: list[str] = []
    if isinstance(node, str):
        return [path] if _kcc_names_other_scope(node, projects, images) else []
    if isinstance(node, list):
        for i, v in enumerate(node):
            found += _kcc_escapes(v, f"{path}[{i}]", projects, images, ns, ref)
        return found
    if not isinstance(node, dict):
        return found
    if ref is not None and _kcc_ref_escapes(node, ref, projects, images, ns):
        return [path]
    for k, v in node.items():
        here = f"{path}.{k}" if path else k
        if k.lower() in FREE_FORM:
            continue
        if k in KCC_SCOPE_FIELDS and isinstance(v, dict | list):
            found.append(here)
        else:
            field = k if k.endswith(("Ref", "Refs")) else None
            found += _kcc_escapes(v, here, projects, images, ns, field)
    return found


def _kcc_names_other_scope(value: str, projects: tuple[str, ...], images: frozenset[str]) -> bool:
    value = KCC_IMAGE.sub(lambda m: " " if m[1] in images else m[0], value)
    if KCC_FOLDER_SEGMENT.search(value):
        return True
    return any(p not in projects for p in KCC_PROJECT_SEGMENT.findall(value))


def _kcc_ref_escapes(
    ref: dict[str, Any], field: str, projects: tuple[str, ...], images: frozenset[str], ns: str
) -> bool:
    if ref.get("namespace", ns) != ns or ref.get("kind") in KCC_SCOPE_KINDS:
        return True
    names_project = field == "projectRef" or ref.get("kind") == "Project"
    external = ref.get("external")
    if external is None:
        # A Project object in the namespace could stand for any project.
        return names_project
    if not isinstance(external, str):
        return True
    # An IAM grant on another project's image is still a grant there.
    if _kcc_names_other_scope(
        external, projects, frozenset() if field == "resourceRef" else images
    ):
        return True
    if names_project:
        # Some resources take their project only from projectRef, so this project's is allowed.
        return not any(external in (p, f"projects/{p}") for p in projects)
    # IAM grants on a resource named only by its global name (a bucket, say) could reach any
    # project, so they must name an object in the namespace, created in this project.
    return field == "resourceRef" and not KCC_PROJECT_SEGMENT.search(external)
