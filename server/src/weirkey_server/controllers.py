"""Cloud resources through Kubernetes controllers: ACK (AWS), ASO (Azure), Config Connector and
Crossplane.

The controller holds the cloud credentials and turns custom resources (a `Bucket` in
`s3.services.k8s.aws`, say) into real cloud resources. Weirkey creates, updates and deletes those
custom resources itself, exactly as approved, and hands out no credentials: a token that can write
them could create anything the controller's cloud identity can.

A request names one resource type the system allows and an object name. `apply` sends the
approved spec with server-side apply; `delete` deletes the object, and the controller then deletes
the cloud resource. Weirkey only touches objects it created, so it can't take over resources
managed some other way. With `config.gitops`, Weirkey commits the object to a GitOps repository
instead and Argo CD applies it; see `gitops`. Annotations, which select regions, accounts or
adoption of existing cloud resources, come only from the system's config, never from a request.
"""

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any, NamedTuple, cast
from urllib.parse import unquote

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from weirkey_server import gitops
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Credential, Grant
from weirkey_server.gitops import ArgoCd, GitRepo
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
# An ARM ID in free text: `subscriptions/<GUID>` anywhere, after `_arm_paths` has URL-decoded the
# text and collapsed repeated slashes, ending at the first character that can't be in an ARM path
# (see `_arm_paths` for `)`). Anywhere, because ARM may accept `x/subscriptions/...` or
# `//subscriptions/...` and an ID that isn't checked can point outside the system.
ARM_PATH = re.compile(
    r"subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"(?:/[^\s\"'\[\]{}<>,;|\\?#]*)?",
    re.IGNORECASE,
)
DECODE_PASSES = 4
log = logging.getLogger(__name__)


def parse_resource(
    ref: str, group_suffix: str, example: str = "buckets.s3.services.k8s.aws/logs"
) -> tuple[str, str, str]:
    """`<plural>.<group>/<name>`, e.g. `buckets.s3.services.k8s.aws/logs`, as its three parts."""
    kind, sep, name = ref.partition("/")
    m = TYPE.match(kind)
    if not sep or not m or not m.group(2).endswith(group_suffix) or not NAME.match(name):
        suffix = f" with a group ending in {group_suffix}" if group_suffix else ""
        raise InvalidInputError(
            f"unsupported resource {ref!r}; use <plural>.<group>/<name>{suffix}, e.g. {example}"
        )
    return m.group(1), m.group(2), name


def _conditions(obj: dict[str, Any]) -> dict[str, dict[str, Any]]:
    found = (obj.get("status") or {}).get("conditions") or []
    return {c["type"]: c for c in found if isinstance(c, dict) and "type" in c}


def _current(
    obj: dict[str, Any], cond: dict[str, Any], generation: int, strict: bool = False
) -> bool:
    """Whether a condition describes this generation of the spec, not an earlier one.

    Controllers that report no observed generation at all are taken at their word, unless strict.
    """
    seen = cond.get("observedGeneration", (obj.get("status") or {}).get("observedGeneration"))
    return seen >= generation if isinstance(seen, int) else not strict


SPEC_DIGEST = "weirkey.dev/spec-sha256"


def _applied(found: dict[str, Any], digest: str | None) -> bool:
    """Whether the live object was applied from the committed spec with this digest."""
    annotations = found.get("metadata", {}).get("annotations") or {}
    return digest is not None and annotations.get(SPEC_DIGEST) == digest


def _within(approved: Any, actual: Any) -> bool:
    """Whether every field of `approved` is still set, to the same value, in `actual`.

    An approved null matches a missing field: the API server drops nulls it doesn't keep.
    """
    if isinstance(approved, dict):
        return isinstance(actual, dict) and all(
            _within(v, actual.get(k)) for k, v in approved.items()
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
    # Whether every ready condition must be True, not just one of them.
    ready_needs_all = False
    # Whether a ready condition without an observed generation is taken as stale.
    ready_needs_generation = False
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
        git: GitRepo | None = None,
        argocd: ArgoCd | None = None,
    ) -> None:
        self._k8s = KubernetesExecutor(kubeconfig, api_client)
        self._sleep = sleep
        self._git = git
        self._argocd = argocd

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
        managed_labels = _parse_managed_labels(cfg.get("managed_labels"))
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
        if cfg.get("managed_labels") is not None:
            plan["managed_labels"] = managed_labels
        if defaults:
            plan["default_annotations"] = defaults
        if "gitops" in cfg:
            plan["gitops"] = gitops.parse_config(grant.system_name, cfg["gitops"])
            plan["request_id"] = grant.request_id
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
        if plan.get("gitops") and not (
            self._git and self._git.ready and self._argocd and self._argocd.ready
        ):
            raise ExecutorError(
                "GitOps changes are not set up here; set WEIRKEY_GITOPS_TOKEN, WEIRKEY_ARGOCD_URL "
                "and WEIRKEY_ARGOCD_TOKEN"
            )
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
                version, kind, categories = self._discover(apis, objects, group, plural)
                obj = _Object(objects, group, version, ns, plural, name, categories)
                managed = plan.get("managed_labels") or MANAGED_BY
                current = obj.get()
                if current is not None and not _ours(current, managed):
                    if managed == MANAGED_BY:
                        raise ExecutorError(
                            f"{ref} exists and was not created by Weirkey; refusing to change it"
                        )
                    raise ExecutorError(
                        f"{ref} exists and does not match the system's managed_labels; "
                        "refusing to change it"
                    )
                if current is not None:
                    self._check_existing(ref, current, plan)
                if plan.get("gitops"):
                    done[ref] = self._run_gitops(plan, obj, current, group, version, kind, deadline)
                elif plan["action"].endswith(".apply"):
                    self._check_apply(ref, current, plan)
                    body = self._manifest(plan, obj, group, version, kind, current)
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

    def _check_existing(self, ref: str, current: dict[str, Any], plan: dict[str, Any]) -> None:
        return

    def _check_apply(self, ref: str, current: dict[str, Any] | None, plan: dict[str, Any]) -> None:
        found = ((current or {}).get("metadata") or {}).get("annotations") or {}
        # An object someone set to be skipped stays skipped: Weirkey won't undo it.
        if any(
            a.get(k) in v for a in (found, plan["annotations"]) for k, v in self.skips_apply.items()
        ):
            raise ExecutorError(
                f"{ref} is annotated so the {self.kind} controller won't apply its "
                "spec; refusing to report a change that won't happen"
            )

    def _manifest(
        self,
        plan: dict[str, Any],
        obj: "_Object",
        group: str,
        version: str,
        kind: str,
        current: dict[str, Any] | None,
    ) -> dict[str, Any]:
        found = ((current or {}).get("metadata") or {}).get("annotations") or {}
        # A default the admin didn't configure never replaces a value someone set.
        kept = {k: found[k] for k in plan.get("default_annotations", ()) if k in found}
        return {
            "apiVersion": f"{group}/{version}",
            "kind": kind,
            "metadata": {
                "name": obj.name,
                "namespace": plan["namespace"],
                "labels": plan.get("managed_labels") or MANAGED_BY,
                "annotations": {**plan["annotations"], **kept},
            },
            "spec": plan["spec"],
        }

    def _run_gitops(
        self,
        plan: dict[str, Any],
        obj: "_Object",
        current: dict[str, Any] | None,
        group: str,
        version: str,
        kind: str,
        deadline: float,
    ) -> dict[str, Any]:
        if not (self._git and self._argocd):
            raise ExecutorError("GitOps changes are not set up here")
        cfg, ns, name = plan["gitops"], plan["namespace"], obj.name
        ref = f"{obj.plural}.{group}/{name}"
        app = cfg["argocd"]
        path = f"{cfg['path']}/{ns}/{obj.plural}.{group}/{name}.json"
        apply = plan["action"].endswith(".apply")
        # Checked before anything is committed: a change Argo CD won't deploy never lands.
        auto, position = self._argocd.check(self._argocd.get(app), cfg["repo"], path)
        content: Any = None
        digest = None
        spec: Any = None
        # Also checked first: Argo CD's prune can't be taken back once Weirkey commits.
        kept = not apply and current is not None and self._kept(current)
        if apply:
            self._check_apply(ref, current, plan)
            manifest = self._manifest(plan, obj, group, version, kind, current)
            # Marks the live object as applied from this spec, so a stale one isn't taken for it.
            spec = manifest["spec"]
            digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
            manifest["metadata"]["annotations"] = {
                **(manifest["metadata"]["annotations"] or {}),
                SPEC_DIGEST: digest,
            }
            defaults = plan.get("default_annotations", ())

            def _build_content(existing: str | None) -> str:
                if existing is not None:
                    self._check_apply(ref, json.loads(existing), plan)
                return _merge_gitops_manifest(manifest, existing, defaults)

            content = _build_content
        managed = plan.get("managed_labels") or MANAGED_BY
        verb = "apply" if apply else "delete"

        def _owned(found: str) -> bool:
            if not gitops.ours(found, managed):
                return False
            self._check_existing(ref, json.loads(found), plan)
            return True

        commit, existed = self._git.change(
            cfg["repo"],
            cfg["branch"],
            path,
            content,
            f"weirkey: {verb} {ref} in {ns}\n\nWeirkey request {plan['request_id']}",
            _owned,
        )
        result: dict[str, Any] = {"commit": commit, "path": path}
        if not apply and current is None and not existed:
            return {**result, "deleted": True, "already_gone": True}
        resource = {"group": group, "kind": kind, "name": name, "namespace": ns}
        # A refresh makes Argo CD see the commit. An app that syncs itself takes no revision.
        self._argocd.get(app, refresh=True)
        synced = False
        while True:
            if not synced:
                revision = None if auto else commit
                synced = self._argocd.sync(app, resource, revision, not apply, position)
            found = obj.get()
            # The digest, over the spec with what config sets, rules out a stale object; the
            # approved fields rule out ones Argo CD left as they were (ignoreDifferences with
            # RespectIgnoreDifferences). A controller may rewrite fields config set.
            if (
                apply
                and found is not None
                and _applied(found, digest)
                and _within(plan["spec"], found.get("spec"))
            ):
                if not _ours(found, managed):
                    raise ExecutorError(f"{ref} was replaced by an object Weirkey didn't create")
                return {**result, **self._wait_ready(obj, found, deadline)}
            if not apply and found is None:
                done = {"deleted": True, "cloud_resource_kept": True} if kept else {"deleted": True}
                return {**result, **done}
            failed = gitops.sync_failure(self._argocd.get(app), commit, resource)
            if failed:
                raise ExecutorError(f"Argo CD couldn't sync {ref}: {failed}")
            if time.monotonic() >= deadline:
                # The change is committed; Argo CD or the controller is still working on it.
                return {**result, "ready": False} if apply else {**result, "deleted": False}
            self._sleep(POLL_SECONDS)

    def _kept(self, current: dict[str, Any]) -> bool:
        annotations = current["metadata"].get("annotations") or {}
        missing = sorted(set(self.explicit_annotations) - set(annotations))
        if missing:
            name = current["metadata"].get("name", "the object")
            raise ExecutorError(
                f"{name} has no {', '.join(missing)} annotation, so Weirkey can't tell whether "
                f"the {self.kind} controller will delete the cloud resource; set it and ask again"
            )
        return any(annotations.get(k) in v for k, v in self.keeps_on_delete.items())

    def _discover(
        self, apis: client.ApisApi, objects: client.CustomObjectsApi, group: str, plural: str
    ) -> tuple[str, str, tuple[str, ...]]:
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
                return version, str(res.kind), tuple(getattr(res, "categories", None) or ())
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
                ready = [conds.get(t, {}) for t in self.ready_conditions]
                done = all if self.ready_needs_all else any
                newer = current["metadata"]["generation"]
                if newer != generation and not _within(applied.get("spec"), current.get("spec")):
                    # Something else changed the approved spec; its outcome isn't this request's.
                    # (Controllers filling in defaults bump the generation but keep it.)
                    return {**result, "superseded_by_generation": newer}
                if done(
                    c.get("status") == "True"
                    and _current(current, c, generation, self.ready_needs_generation)
                    for c in ready
                ):
                    result["ready"] = True
                    return result
            if time.monotonic() >= deadline:
                # The change is in; the controller is still working on it.
                return result
            self._sleep(POLL_SECONDS)
            current = obj.get()

    def _propagation(self, obj: "_Object", current: dict[str, Any]) -> str | None:
        """The Kubernetes propagationPolicy of a delete; None leaves the API server's default."""
        return None

    def _delete(
        self, obj: "_Object", current: dict[str, Any] | None, deadline: float
    ) -> dict[str, Any]:
        if current is None:
            return {"deleted": True, "already_gone": True}
        meta = current["metadata"]
        kept = self._kept(current)
        # Only the object that was checked is deleted, never a replacement.
        obj.delete(meta["uid"], self._propagation(obj, current))
        # Finalizers keep the object until the controller has deleted the cloud resource.
        while obj.get() is not None:
            if time.monotonic() >= deadline:
                return {"deleted": False}
            self._sleep(POLL_SECONDS)
        # With a retain policy the controller lets the object go and leaves the cloud resource.
        return {"deleted": True, "cloud_resource_kept": True} if kept else {"deleted": True}


_K8S_LABEL_NAME = re.compile(r"^[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")
_K8S_LABEL_PREFIX = re.compile(
    r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*$"
)


def _valid_k8s_label_key(key: str) -> bool:
    if "/" in key:
        prefix, _, name = key.partition("/")
        if (
            "/" in name
            or not prefix
            or len(prefix) > 253
            or not _K8S_LABEL_PREFIX.fullmatch(prefix)
        ):
            return False
    else:
        name = key
    return bool(_K8S_LABEL_NAME.fullmatch(name))


def _parse_managed_labels(raw: Any) -> dict[str, str]:
    if raw is None:
        return dict(MANAGED_BY)
    if (
        not isinstance(raw, dict)
        or not raw
        or not all(
            isinstance(k, str)
            and _valid_k8s_label_key(k)
            and isinstance(v, str)
            and _K8S_LABEL_NAME.fullmatch(v)
            for k, v in raw.items()
        )
    ):
        raise InvalidInputError(
            "config.managed_labels must be a non-empty map of valid Kubernetes label keys to "
            "non-empty label values"
        )
    return dict(raw)


def _merge_gitops_manifest(
    manifest: dict[str, Any], existing: str | None, default_annotations: Any = ()
) -> str:
    if existing is None:
        return json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    prior_meta = (json.loads(existing).get("metadata") or {}) if existing else {}
    prior_labels = prior_meta.get("labels") or {}
    prior_annotations = prior_meta.get("annotations") or {}
    merged = {
        **manifest,
        "metadata": {
            **manifest["metadata"],
            "labels": {**prior_labels, **(manifest["metadata"].get("labels") or {})},
            "annotations": {
                **prior_annotations,
                **(manifest["metadata"].get("annotations") or {}),
                **{k: prior_annotations[k] for k in default_annotations if k in prior_annotations},
            },
        },
    }
    return json.dumps(merged, indent=2, sort_keys=True) + "\n"


def _ours(obj: dict[str, Any], managed: dict[str, str] = MANAGED_BY) -> bool:
    labels = (obj.get("metadata") or {}).get("labels") or {}
    return all(labels.get(k) == v for k, v in managed.items())


class _Object:
    def __init__(
        self,
        api: client.CustomObjectsApi,
        group: str,
        version: str,
        ns: str,
        plural: str,
        name: str,
        categories: tuple[str, ...] = (),
    ) -> None:
        self._api, self._args = api, (group, version, ns, plural, name)
        self.plural, self.name, self.categories = plural, name, categories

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

    def delete(self, uid: str, propagation: str | None = None) -> None:
        options = client.V1DeleteOptions(
            preconditions=client.V1Preconditions(uid=uid), propagation_policy=propagation
        )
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

    def _check_existing(self, ref: str, current: dict[str, Any], plan: dict[str, Any]) -> None:
        annotations = (current.get("metadata") or {}).get("annotations") or {}
        expected = plan.get("annotations") or {}
        for key in (
            "services.k8s.aws/owner-account-id",
            "services.k8s.aws/region",
            "services.k8s.aws/adoption-policy",
            "services.k8s.aws/adoption-fields",
        ):
            if annotations.get(key) != expected.get(key):
                raise ExecutorError(
                    f"{ref} has {key}={annotations.get(key)!r} "
                    f"(expected {expected.get(key)!r}); refusing to change it"
                )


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
        cfg = grant.system_config
        scopes = cfg.get("arm_scopes") or []
        if not isinstance(scopes, list) or not all(_arm_scope(s) for s in scopes):
            raise InvalidInputError(
                "config.arm_scopes must list ARM IDs, e.g. /subscriptions/<id>/resourceGroups/<rg>"
            )
        plan["arm_scopes"] = scopes
        if cfg.get("allow_azure_name") is True:
            plan["allow_azure_name"] = True
        spec = plan.get("spec")
        if spec is None:
            return plan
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
        for path, arm_id in _arm_ids(spec, "spec"):
            if not any(_arm_within(arm_id, s) for s in scopes):
                raise InvalidInputError(
                    f"{path} {arm_id!r} is outside the ARM scopes {grant.system_name} allows "
                    "(config.arm_scopes)"
                )
        return plan

    def _check_existing(self, ref: str, current: dict[str, Any], plan: dict[str, Any]) -> None:
        spec = current.get("spec")
        if not isinstance(spec, dict):
            return
        obj_name = (current.get("metadata") or {}).get("name")
        if (
            "azureName" in spec
            and spec["azureName"] != obj_name
            and plan.get("allow_azure_name") is not True
        ):
            raise ExecutorError(
                f"{ref} sets spec.azureName={spec['azureName']!r} (differs from {obj_name!r}); "
                "refusing to change it unless config.allow_azure_name is set"
            )
        owner = spec.get("owner")
        if owner is not None and (not isinstance(owner, dict) or "armId" in owner):
            raise ExecutorError(
                f"{ref} has spec.owner outside the request's namespace; refusing to change it"
            )
        scopes = plan.get("arm_scopes") or []
        for path, arm_id in _arm_ids(spec, "spec"):
            if not any(_arm_within(arm_id, s) for s in scopes):
                raise ExecutorError(
                    f"{ref} has {path} {arm_id!r} outside config.arm_scopes; refusing to change it"
                )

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
    `)` without its `(`, as in `(<id>)`, is cut off. Percent-encoding is decoded until none is
    left, so `%2Fsubscriptions%2F...` (or `%252F...`) is found too."""
    found = []
    for arm_id in ARM_PATH.findall(re.sub(r"/{2,}", "/", _decoded(text))):
        while arm_id.endswith(")") and arm_id.count(")") > arm_id.count("("):
            arm_id = arm_id[:-1]
        found.append(f"/{arm_id}")
    return found


def _decoded(text: str) -> str:
    """`text` with percent-encoding decoded until none is left, refusing text encoded more than
    `DECODE_PASSES` times rather than rescanning it once per layer."""
    for _ in range(DECODE_PASSES):
        decoded = unquote(text)
        if decoded == text:
            return text
        text = decoded
    raise InvalidInputError(
        f"{text[:100]!r} is percent-encoded more than {DECODE_PASSES} times; decode it first"
    )


def _arm_scope(scope: Any) -> bool:
    """Whether a configured ARM scope names at least a subscription, with no empty segments."""
    if not isinstance(scope, str):
        return False
    parts = _decoded(scope).strip("/").split("/")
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
    parts = _decoded(arm_id).lower().strip("/").split("/")
    want = _decoded(scope).lower().strip("/").split("/")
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
# Service accounts name their project in their email: `x@<id>.iam.gserviceaccount.com`, or by
# number for Google's (`service-<n>@gcp-sa-pubsub...`, `<n>-compute@developer...`), and workload
# identity pools as `<id>.svc.id.goog`. `example.com:proj` is written `proj.example.com`.
KCC_ACCOUNT = re.compile(r"([a-z0-9][a-z0-9._-]*)@([a-z0-9.-]*)\.gserviceaccount\.com", re.I)
KCC_ACCOUNT_NUMBER = re.compile(r"(?:service-|bq-|p)?(\d+)(?:-|$)")
KCC_WORKLOAD_POOL = re.compile(r"([a-z0-9.-]+)\.svc\.id\.goog", re.I)
# Fields that hold a bare project ID or number, such as BigQuery access entries' `projectId`.
# Compared with `_` removed and in lower case, so `project_id` counts too.
KCC_PROJECT_KEYS = frozenset({"project", "projectid", "projectnumber"})
# Fields that hold BigQuery table names, `<project>.<dataset>.<table>` or `<project>:<dataset>...`:
# a Pub/Sub subscription's `bigqueryConfig.table`, or SQL in a BigQuery kind's `query`.
KCC_TABLE_KEYS = frozenset({"table"})
KCC_SQL_KEYS = frozenset({"query"})
# A table name with backticks removed: three or more parts, or two whose first holds `-` or `:`,
# which only a project can (datasets can't). `example.com:proj` is a domain-scoped project.
# Project IDs and a domain's last label start with a letter (other labels needn't); a number
# counts only as `<n>.<b>.<c>`, so `-1.5`, `12:30:00` and `2.0:1.0` aren't names.
KCC_TABLE_NAME = re.compile(
    r"(?<![\w.$:-])((?:(?:[\w-]+\.)+[a-z][\w-]*:)?(?:[a-z][\w-]*|\d+))([.:])([\w$-]+)(\.[\w$*-]+)?",
    re.I,
)
# Kinds that run SQL, a job or code from the spec as Config Connector's identity or a service
# account (a default one when the spec names none), so they reach whatever that account can;
# queries can build table names no check can see, and code can call any Google API.
KCC_JOB_KINDS = frozenset(
    {
        "bigqueryjobs.bigquery.cnrm.cloud.google.com",
        "bigquerydatatransferconfigs.bigquerydatatransfer.cnrm.cloud.google.com",
        "dataflowjobs.dataflow.cnrm.cloud.google.com",
        "dataflowflextemplatejobs.dataflow.cnrm.cloud.google.com",
        "computeinstances.compute.cnrm.cloud.google.com",
        "computeinstancetemplates.compute.cnrm.cloud.google.com",
        "computeregioninstancetemplates.compute.cnrm.cloud.google.com",
        "runservices.run.cnrm.cloud.google.com",
        "runjobs.run.cnrm.cloud.google.com",
        "cloudfunctionsfunctions.cloudfunctions.cnrm.cloud.google.com",
        "cloudfunctions2functions.cloudfunctions2.cnrm.cloud.google.com",
        "cloudschedulerjobs.cloudscheduler.cnrm.cloud.google.com",
        "workflowsworkflows.workflows.cnrm.cloud.google.com",
        "cloudbuildtriggers.cloudbuild.cnrm.cloud.google.com",
        "dataprocclusters.dataproc.cnrm.cloud.google.com",
        "dataprocworkflowtemplates.dataproc.cnrm.cloud.google.com",
    }
)
# Anything a service account email could be written in: text between separators such as `:` in
# `serviceAccount:x@...` or `/` in `projects/p/serviceAccounts/x@...`.
KCC_ACCOUNT_TOKEN = re.compile(r"[^\s:/,;=\"'`()\[\]{}<>]+")
# Where text names a service account in some form other than its email, such as its numeric
# ID: an IAM member `serviceAccount:<x>` or a path `serviceAccounts/<x>`, in lower case.
# An account's email or ID starts with a letter or digit; `serviceAccount:%` in SQL names none.
KCC_ACCOUNT_MENTION = re.compile(r"serviceaccount(?::|s/)([a-z0-9][^\s/:,;\"'`()\]{}<>?#&]*)")
KCC_FIELD_NAME = re.compile(r"[a-z0-9_]+")
# A service account's resource name, before its email or ID.
KCC_ACCOUNT_PATH = re.compile(r"^projects/[^/]+/serviceaccounts/")
# Google-owned service agent domains that name the project only by number.
KCC_AGENT_DOMAINS = frozenset(
    {
        "compute-system.iam",
        "gs-project-accounts.iam",
        "bigquery-encryption.iam",
        "container-engine-robot.iam",
        "containerregistry.iam",
        "serverless-robot-prod.iam",
        "gcf-admin-robot.iam",
        "dataflow-service-producer-prod.iam",
        "dataproc-accounts.iam",
        "cloudcomposer-accounts.iam",
        "cloud-ml.google.com.iam",
        "cloud-redis.iam",
        "cloud-filer.iam",
        "cloud-tpu.iam",
        "firebase-rules.iam",
        "genomics-api.google.com.iam",
        "developer",
        "cloudservices",
        "cloudbuild",
    }
)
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
        bare = grant.system_config.get("allow_bare_refs") or []
        if not isinstance(bare, list) or not all(
            isinstance(f, str) and f.endswith(("Ref", "Refs")) and f != "resourceRef" for f in bare
        ):
            raise InvalidInputError(
                "config.allow_bare_refs must list reference fields other than resourceRef, "
                'e.g. ["networkRef"]'
            )
        jobs = grant.system_config.get("allow_job_kinds") or []
        if not isinstance(jobs, list) or not all(isinstance(k, str) for k in jobs):
            raise InvalidInputError(
                "config.allow_job_kinds must list resource types, "
                'e.g. ["bigqueryjobs.bigquery.cnrm.cloud.google.com"]'
            )
        accounts = grant.system_config.get("allow_service_accounts") or []
        if not isinstance(accounts, list) or not all(
            isinstance(a, str) and KCC_ACCOUNT.fullmatch(a) for a in accounts
        ):
            raise InvalidInputError(
                "config.allow_service_accounts must list service account emails, "
                'e.g. ["app@my-project.iam.gserviceaccount.com"]'
            )
        kinds = set()
        for ref in plan["resources"]:
            plural, group, _ = parse_resource(ref, self.group_suffix, self.example)
            kinds.add((plural, group))
        if "spec" in plan:
            for plural, group in sorted(kinds):
                kind = f"{plural}.{group}"
                if kind in KCC_JOB_KINDS and kind not in jobs:
                    raise InvalidInputError(
                        f"{kind} runs the SQL, job or code in its spec as Config Connector's "
                        "identity or a service account, which may reach other projects; list it "
                        "in config.allow_job_kinds only if those accounts reach nothing outside "
                        f"{project}"
                    )
        sql = any(group.startswith("bigquery") for _, group in kinds)
        spec = plan.get("spec") or {}
        scope = _KccScope(projects, images, plan["namespace"], frozenset(bare), sql)
        named = _kcc_escapes(spec, "", scope, ref=None)
        if named:
            raise InvalidInputError(
                f"spec can't set {', '.join(named)}: {grant.system_name} creates resources "
                f"only in project {project}"
            )
        unlisted = _kcc_unlisted_accounts(spec, "", frozenset(a.lower() for a in accounts))
        if unlisted:
            raise InvalidInputError(
                f"spec can't set {', '.join(dict.fromkeys(unlisted))}: {grant.system_name} lets "
                "requests name only the service accounts in config.allow_service_accounts, by "
                'email, e.g. {"serviceAccountRef": {"external": "<listed email>"}}'
            )
        allow_resource_id = grant.system_config.get("allow_resource_id") is True
        plan["allow_resource_id"] = allow_resource_id
        if "resourceID" in spec and not allow_resource_id:
            # Names the cloud resource apart from the object, so a create could adopt any of them.
            raise InvalidInputError(
                f"spec can't set resourceID on {grant.system_name}: the cloud name is the "
                "object's name, so approvers see it; set config.allow_resource_id to allow it"
            )
        return plan

    def _check_existing(self, ref: str, current: dict[str, Any], plan: dict[str, Any]) -> None:
        project = plan["annotations"][KCC_PROJECT]
        meta = current.get("metadata") or {}
        annotations = meta.get("annotations") or {}
        if annotations.get(KCC_PROJECT) != project or any(
            a in annotations for a in KCC_OTHER_SCOPES
        ):
            raise ExecutorError(f"{ref} is not scoped to project {project}; refusing to change it")
        spec = current.get("spec")
        if isinstance(spec, dict):
            obj_name = meta.get("name")
            if (
                "resourceID" in spec
                and spec["resourceID"] != obj_name
                and plan.get("allow_resource_id") is not True
            ):
                raise ExecutorError(
                    f"{ref} sets spec.resourceID={spec['resourceID']!r} "
                    f"(differs from {obj_name!r}); refusing to change it unless "
                    "config.allow_resource_id is set"
                )
            if any(k in spec for k in KCC_SCOPE_FIELDS):
                raise ExecutorError(
                    f"{ref} is not scoped to project {project}; refusing to change it"
                )
            if "projectRef" in spec:
                pref = spec["projectRef"]
                if (
                    not isinstance(pref, dict)
                    or set(pref) != {"external"}
                    or not _kcc_is_own_project(pref["external"], (project,))
                ):
                    raise ExecutorError(
                        f"{ref} is not scoped to project {project}; refusing to change it"
                    )

    def failure(self, conditions: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        ready = conditions.get("Ready")
        if (
            ready
            and ready.get("status") == "False"
            and ready.get("reason") in self.terminal_reasons
        ):
            return ready
        return None


class _KccScope(NamedTuple):
    projects: tuple[str, ...]
    images: frozenset[str]
    ns: str
    bare_refs: frozenset[str]
    sql: bool = False  # whether `query` fields hold BigQuery SQL


def _kcc_escapes(node: Any, path: str, scope: _KccScope, ref: str | None) -> list[str]:
    """Where a spec points outside the system's project, namespace or into a folder or org.

    `ref` is the field holding `node` when that is a reference: Config Connector names every
    reference field `...Ref` or `...Refs` (`resourceRef`, `networkRefs`). Other maps, such as
    labels, are free-form, so they are skipped. Any other string naming `projects/<id>`,
    `folders/<id>` or `organizations/<id>` (a KafkaConnect secret path, say), or a service account
    or workload identity pool, must name this project, by ID or by `config.project_number`, unless
    it is an image from a project in `images`. A field named for a project (`projectId`,
    `project`, `projectNumber`) at any depth must hold this project, and BigQuery table names in
    `table` fields, or in `query` fields of BigQuery kinds, must be in it.
    """
    found: list[str] = []
    if isinstance(node, str):
        return [path] if _kcc_names_other_scope(node, scope.projects, scope.images) else []
    if isinstance(node, list):
        for i, v in enumerate(node):
            found += _kcc_escapes(v, f"{path}[{i}]", scope, ref)
        return found
    if not isinstance(node, dict):
        return found
    if ref is not None:
        escape = _kcc_ref_escapes(node, ref, scope)
        if escape:
            return [path if escape is True else f"{path} ({escape})"]
    for k, v in node.items():
        here = f"{path}.{k}" if path else k
        low = k.lower()
        if low in FREE_FORM:
            continue
        if k in KCC_SCOPE_FIELDS and isinstance(v, dict | list):
            found.append(here)
        elif low.replace("_", "") in KCC_PROJECT_KEYS:
            if not _kcc_is_own_project(v, scope.projects):
                found.append(here)
        elif (
            isinstance(v, str)
            and (low in KCC_TABLE_KEYS or (scope.sql and low in KCC_SQL_KEYS))
            and _kcc_names_other_table(v, scope.projects)
        ):
            found.append(here)
        else:
            field = k if k.endswith(("Ref", "Refs")) else None
            found += _kcc_escapes(v, here, scope, field)
    return found


def _kcc_unlisted_accounts(
    node: Any, path: str, allowed: frozenset[str], ref: str | None = None
) -> list[str]:
    """Where a spec names a service account not in `allowed`, outside labels, tags and
    annotations. A service account picks whose access a resource's code runs with, so even one
    in the system's project, such as Config Connector's own, must be listed.

    Only a listed email counts as naming a listed account. So a reference to a service account
    (a `...serviceAccountRef(s)` field, or one of kind `IAMServiceAccount`) must carry
    `external` with a listed email, alone or as `projects/<p>/serviceAccounts/<email>`: a `name`
    stands for whatever account an object in the namespace has, and a numeric ID for any account;
    neither can be checked here. Fields named for a service account must hold a listed email,
    and so must every `serviceAccount:` member and `serviceAccounts/` path, even percent-encoded.
    Anything naming `gserviceaccount.com` that isn't exactly a listed email, say
    `x%40p.iam...`, counts too."""
    if isinstance(node, str):
        return [path] if _kcc_names_unlisted_account(node, allowed) else []
    found: list[str] = []
    if isinstance(node, list):
        for i, v in enumerate(node):
            found += _kcc_unlisted_accounts(v, f"{path}[{i}]", allowed, ref)
    elif isinstance(node, dict):
        if _kcc_is_account_ref(node, ref) and not _kcc_is_listed_account_ref(node, allowed):
            return [path]
        for k, v in node.items():
            here = f"{path}.{k}" if path else str(k)
            low = str(k).lower()
            if low in FREE_FORM:
                continue
            field = str(k) if low.endswith(("ref", "refs")) else None
            if field is None and "serviceaccount" in low and KCC_FIELD_NAME.fullmatch(low):
                values = v if isinstance(v, list) else [v]
                if any(_kcc_is_unlisted_account_value(x, allowed) for x in values):
                    found.append(here)
            found += _kcc_unlisted_accounts(k, here, allowed)
            found += _kcc_unlisted_accounts(v, here, allowed, field)
    return found


def _kcc_is_account_ref(node: dict[str, Any], ref: str | None) -> bool:
    kind = node.get("kind")
    if isinstance(kind, str) and "serviceaccount" in kind.lower():
        return True
    return ref is not None and "serviceaccount" in ref.lower()


def _kcc_is_listed_account_ref(node: dict[str, Any], allowed: frozenset[str]) -> bool:
    if set(node) - {"external", "kind", "namespace", "apiVersion"}:
        return False
    external = node.get("external")
    if not isinstance(external, str):
        return False
    account = KCC_ACCOUNT_PATH.sub("", external.lower(), count=1)
    return account in allowed


def _kcc_is_unlisted_account_value(value: Any, allowed: frozenset[str]) -> bool:
    """Whether a field named for a service account holds anything but a listed email."""
    if isinstance(value, dict | list | bool) or value is None:
        return False  # maps and lists are checked as references and fields inside them
    return not (isinstance(value, str) and value.lower() in allowed)


def _kcc_names_unlisted_account(value: str, allowed: frozenset[str]) -> bool:
    for text in {value.lower(), _decoded(value).lower()}:
        tokens = KCC_ACCOUNT_TOKEN.findall(text)
        if any("gserviceaccount.com" in t and t not in allowed for t in tokens):
            return True
        for account in KCC_ACCOUNT_MENTION.findall(text):
            if account not in allowed and not KCC_WORKLOAD_POOL.fullmatch(
                account.partition("[")[0]
            ):
                return True
    return False


def _kcc_named_projects(value: str) -> list[str]:
    """Every project `value` names, by path, service account or workload identity pool. A
    service account whose project can't be told is named as `""`, which is never a project."""
    named = KCC_PROJECT_SEGMENT.findall(value)
    for local, domain in KCC_ACCOUNT.findall(value):
        local, domain = local.lower(), domain.lower()
        number = KCC_ACCOUNT_NUMBER.match(local)
        if domain.startswith("gcp-sa-") or domain in KCC_AGENT_DOMAINS:
            named.append(number[1] if number else "")
        elif domain.endswith(".iam"):
            named.append(domain.removesuffix(".iam"))
        elif domain == "appspot":
            named.append(local)
        else:
            named.append("")
    named += [p.lower() for p in KCC_WORKLOAD_POOL.findall(value)]
    return named


def _kcc_names_other_scope(value: str, projects: tuple[str, ...], images: frozenset[str]) -> bool:
    value = KCC_IMAGE.sub(lambda m: " " if m[1] in images else m[0], value)
    if KCC_FOLDER_SEGMENT.search(value):
        return True
    # Emails and pool domains write `example.com:proj` as `proj.example.com`.
    own = set(projects) | {".".join(reversed(p.split(":", 1))) for p in projects if ":" in p}
    return any(p not in own for p in _kcc_named_projects(value))


def _kcc_is_own_project(value: Any, projects: tuple[str, ...]) -> bool:
    if isinstance(value, bool) or not isinstance(value, str | int):
        return False
    return any(str(value) in (p, f"projects/{p}") for p in projects)


def _kcc_names_other_table(value: str, projects: tuple[str, ...]) -> bool:
    """Whether `value` (a table name or SQL) names a BigQuery table or dataset in another
    project. Anything that reads as `<a>.<b>.<c>` counts, so a struct field reached through a
    table alias (`t.a.b`) is refused too; write `(t.a).b`."""
    for m in KCC_TABLE_NAME.finditer(value.replace("`", "")):
        first, sep, _, third = m.groups()
        if first.isdigit() and (sep != "." or not third):
            continue
        if (third or sep == ":" or "-" in first or ":" in first) and first not in projects:
            return True
    return False


def _kcc_ref_escapes(ref: dict[str, Any], field: str, scope: _KccScope) -> bool | str:
    """True, or why, if a reference points outside the system's project or namespace."""
    if ref.get("namespace", scope.ns) != scope.ns or ref.get("kind") in KCC_SCOPE_KINDS:
        return True
    names_project = field == "projectRef" or ref.get("kind") == "Project"
    external = ref.get("external")
    if external is None:
        # A Project object in the namespace could stand for any project.
        return names_project
    if not isinstance(external, str):
        return True
    # An IAM grant on another project's image is still a grant there.
    images = frozenset() if field == "resourceRef" else scope.images
    if _kcc_names_other_scope(external, scope.projects, images):
        return True
    if names_project:
        # Some resources take their project only from projectRef, so this project's is allowed.
        return not any(external in (p, f"projects/{p}") for p in scope.projects)
    if _kcc_named_projects(external):
        return False
    # A bare name (a bucket's, say) could be in any project, so it must name an object in the
    # namespace, created in this project. Where a field's bare names resolve in the resource's
    # own project (a network), the system's admin can allow them.
    if field == "resourceRef":
        return True
    if field in scope.bare_refs:
        return False
    return "a bare external name; see config.allow_bare_refs"


# Fields of a Crossplane spec that pick credentials, the Composition, what gets deleted or
# where secrets go. Only the system's config sets them, never a request.
CROSSPLANE_RESERVED = frozenset(
    {
        "claimRef",
        "compositeDeletePolicy",
        "compositionRef",
        "compositionRevisionRef",
        "compositionRevisionSelector",
        "compositionSelector",
        "compositionUpdatePolicy",
        "crossplane",
        "deletionPolicy",
        "managementPolicies",
        "providerConfigRef",
        "publishConnectionDetailsTo",
        "resourceRef",
        "resourceRefs",
        "writeConnectionSecretToRef",
    }
)
CROSSPLANE_PAUSED = "crossplane.io/paused"
PROVIDER_CONFIG_KINDS = ("ProviderConfig", "ClusterProviderConfig")


class CrossplaneExecutor(ControllerExecutor):
    """Crossplane: systems of kind `crossplane`, actions `crossplane.apply`/`crossplane.delete`.

    Serves namespaced managed resources, composite resources (Crossplane v2) and claims (v1),
    told apart by their CRD's category. A request sets only the resource's own fields: the
    system's config picks the provider config of managed resources and the Composition of
    composite resources and claims, which then stay on the Composition revision they started
    with (`compositionUpdatePolicy: Manual`), so a later edit of the Composition can't change
    what was approved.
    """

    kind = "crossplane"
    prefix = "crossplane"
    group_suffix = ""  # platform teams name their own API groups; config.kinds lists them
    example = "postgresinstances.platform.example.org/orders-db"
    ready_conditions = ("Ready", "Synced")
    ready_needs_all = True
    ready_needs_generation = True
    skips_apply = {CROSSPLANE_PAUSED: {"true"}}

    def plan(self, grant: Grant) -> dict[str, Any]:
        plan = super().plan(grant)
        cfg = grant.system_config
        theirs = sorted(a for a in plan["annotations"] if a.startswith("crossplane.io/"))
        if theirs:
            # external-name would make every object adopt the same cloud resource.
            raise InvalidInputError(f"config.annotations can't set {', '.join(theirs)}")
        compositions = cfg.get("compositions") or {}
        if not isinstance(compositions, dict) or not all(
            k in cfg["kinds"] and isinstance(v, str) and NAME.match(v)
            for k, v in compositions.items()
        ):
            raise InvalidInputError(
                "config.compositions must map types in config.kinds to Composition names, "
                f'e.g. {{"{self.example.partition("/")[0]}": "postgres-aws"}}'
            )
        provider = cfg.get("provider_config")
        if provider is not None and not (
            isinstance(provider, dict)
            and set(provider) == {"kind", "name"}
            and provider["kind"] in PROVIDER_CONFIG_KINDS
            and isinstance(provider["name"], str)
            and NAME.match(provider["name"])
        ):
            raise InvalidInputError(
                'config.provider_config must be {"kind": "ProviderConfig" or '
                '"ClusterProviderConfig", "name": ...}'
            )
        revisions = cfg.get("composition_revisions") or {}
        # Crossplane names a revision <composition>-<7 hex digits>, and runs a pinned revision
        # even if it belongs to another Composition.
        if not isinstance(revisions, dict) or not all(
            k in compositions
            and isinstance(v, str)
            and re.fullmatch(re.escape(compositions[k]) + r"-[0-9a-f]{7}", v)
            for k, v in revisions.items()
        ):
            raise InvalidInputError(
                "config.composition_revisions must map types in config.compositions to "
                "revisions of their Composition, e.g. postgres-aws-1a2b3c4"
            )
        plan["compositions"] = compositions
        plan["composition_revisions"] = revisions
        plan["provider_config"] = provider
        spec = plan.get("spec")
        if spec is not None:
            named = sorted(set(spec) & CROSSPLANE_RESERVED) + _crossplane_escapes(
                spec, "", plan["namespace"], ref=False
            )
            if named:
                raise InvalidInputError(
                    f"spec can't set {', '.join(named)}: on {grant.system_name} the system's "
                    "config picks credentials, Compositions, deletion and connection secrets"
                )
        return plan

    def _check_existing(self, ref: str, current: dict[str, Any], plan: dict[str, Any]) -> None:
        spec = current.get("spec")
        if not isinstance(spec, dict):
            return
        if "providerConfigRef" in spec:
            want = plan.get("provider_config")
            got = spec["providerConfigRef"]
            if (
                want is None
                or not isinstance(got, dict)
                or got.get("name") != want["name"]
                or (got.get("kind") is not None and got.get("kind") != want["kind"])
            ):
                raise ExecutorError(
                    f"{ref} uses a different providerConfigRef than config.provider_config; "
                    "refusing to change it"
                )
        kind_ref = ref.partition("/")[0]
        want_comp = (plan.get("compositions") or {}).get(kind_ref)
        for container in (spec, spec.get("crossplane")):
            if isinstance(container, dict) and "compositionRef" in container:
                comp_ref = container["compositionRef"]
                if (
                    want_comp is None
                    or not isinstance(comp_ref, dict)
                    or comp_ref.get("name") != want_comp
                ):
                    raise ExecutorError(
                        f"{ref} uses a different compositionRef than config.compositions; "
                        "refusing to change it"
                    )

    def _manifest(
        self,
        plan: dict[str, Any],
        obj: "_Object",
        group: str,
        version: str,
        kind: str,
        current: dict[str, Any] | None,
    ) -> dict[str, Any]:
        manifest = super()._manifest(plan, obj, group, version, kind, current)
        spec = dict(manifest["spec"])
        ref = f"{obj.plural}.{group}"
        if "managed" in obj.categories:
            if plan["provider_config"] is None:
                raise ExecutorError(
                    f"{ref} is a Crossplane managed resource; set config.provider_config, "
                    "so a request can't fall back to the default provider config's credentials"
                )
            spec["providerConfigRef"] = plan["provider_config"]
        elif "composite" in obj.categories or "claim" in obj.categories:
            composition = plan["compositions"].get(ref)
            if composition is None:
                raise ExecutorError(f"config.compositions names no Composition for {ref}")
            pin: dict[str, Any] = {
                "compositionRef": {"name": composition},
                "compositionUpdatePolicy": "Manual",
            }
            revision = plan.get("composition_revisions", {}).get(ref)
            if revision is not None:
                pin["compositionRevisionRef"] = {"name": revision}
            # v2 composite resources keep these under spec.crossplane; claims at the top.
            if "composite" in obj.categories:
                spec["crossplane"] = pin
            else:
                spec.update(pin, compositeDeletePolicy="Foreground")
        else:
            raise ExecutorError(f"{ref} isn't a Crossplane managed, composite or claim type")
        manifest["spec"] = spec
        return manifest

    def _wait_ready(
        self, obj: "_Object", applied: dict[str, Any], deadline: float
    ) -> dict[str, Any]:
        result = super()._wait_ready(obj, applied, deadline)
        if "managed" in obj.categories:
            return result
        # Record what Crossplane uses: an XRD's enforced Composition replaces the configured one,
        # and Crossplane picks the revision when it first reconciles. A claim's revision is on
        # its cluster-scoped composite resource.
        spec = (obj.get() or applied).get("spec") or {}
        pin = (spec.get("crossplane") or {}) if "composite" in obj.categories else spec
        used = {"composition": (pin.get("compositionRef") or {}).get("name")}
        if "composite" in obj.categories:
            used["composition_revision"] = (pin.get("compositionRevisionRef") or {}).get("name")
        return {**result, **used}

    def _propagation(self, obj: "_Object", current: dict[str, Any]) -> str | None:
        # Keeps a composite resource until what it composed is gone, so a delete isn't done
        # early. Not with a Foreground or Pipeline policy from its Composition: those already
        # wait, and an explicit propagation would make Crossplane skip the pipeline's steps.
        recorded = ((current.get("status") or {}).get("crossplane") or {}).get("deletionPolicy")
        if "composite" in obj.categories and recorded not in ("Foreground", "Pipeline"):
            return "Foreground"
        return None

    def _kept(self, current: dict[str, Any]) -> bool:
        meta, spec = current["metadata"], current.get("spec") or {}
        if (meta.get("annotations") or {}).get(CROSSPLANE_PAUSED) == "true":
            raise ExecutorError(
                f"{meta.get('name', 'the object')} is paused, so Crossplane won't delete it"
            )
        policies = spec.get("managementPolicies")
        keeps = isinstance(policies, list) and not {"*", "Delete"} & set(policies)
        return keeps or spec.get("deletionPolicy") == "Orphan"


def _crossplane_escapes(node: Any, path: str, ns: str, ref: bool) -> list[str]:
    """Fields anywhere in a spec that name a provider config, or a reference or selector into
    another namespace. Free-form maps (tags, labels, annotations) are skipped."""
    found: list[str] = []
    if isinstance(node, list):
        for i, v in enumerate(node):
            found += _crossplane_escapes(v, f"{path}[{i}]", ns, ref)
    elif isinstance(node, dict):
        if ref and node.get("namespace", ns) != ns:
            found.append(f"{path}.namespace")
        for k, v in node.items():
            here = f"{path}.{k}" if path else k
            if k.lower() in FREE_FORM:
                continue
            if "providerconfig" in k.lower():
                found.append(here)
                continue
            found += _crossplane_escapes(v, here, ns, k.endswith(("Ref", "Refs", "Selector")))
    return found
