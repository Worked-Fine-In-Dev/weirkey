"""Flux connector: approved reconcile, suspend and resume of Flux HelmReleases and Kustomizations.

Flux holds the cluster credentials and reconciles Helm charts and Kustomize overlays from Git or
OCI sources. Weirkey never hands out cluster credentials; it patches only the approved Flux
object's reconcile annotation or `spec.suspend`, checking the system's namespace and optional
resource allowlist first.
"""

import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import RUN_GRACE, Credential, Grant, is_name_list
from weirkey_server.k8s import NAME, TIMEOUT, namespace_for
from weirkey_server.models import utcnow

POLL_SECONDS = 5.0
DEFAULT_WAIT_SECONDS = 600
MAX_WAIT_SECONDS = 3600
REQUESTED_AT = "reconcile.fluxcd.io/requestedAt"
API_VERSION = re.compile(r"^v[0-9][a-z0-9]*$")
# Flux sets lastHandledReconcileAt before retrying while a source or dependency is still loading.
TRANSIENT_REASONS = {
    "SourceNotReady",
    "ArtifactNotReady",
    "DependencyNotReady",
    "Progressing",
    "Reconciling",
}

KINDS = {
    "helmrelease": "helmrelease",
    "helmreleases": "helmrelease",
    "hr": "helmrelease",
    "kustomization": "kustomization",
    "kustomizations": "kustomization",
    "ks": "kustomization",
}
CRD = {
    "helmrelease": ("helm.toolkit.fluxcd.io", "v2", "helmreleases"),
    "kustomization": ("kustomize.toolkit.fluxcd.io", "v1", "kustomizations"),
}
PARAMS = {
    "flux.reconcile": {"namespace", "wait_seconds"},
    "flux.suspend": {"namespace"},
    "flux.resume": {"namespace", "reconcile", "wait_seconds"},
}


def parse_resource(ref: str) -> tuple[str, str]:
    """`helmrelease/<name>` or `kustomization/<name>` (and short aliases)."""
    kind, sep, name = ref.partition("/")
    if not sep or kind.lower() not in KINDS or not NAME.match(name):
        raise InvalidInputError(
            f"unsupported Flux resource {ref!r}; use helmrelease/<name> or kustomization/<name>"
        )
    return KINDS[kind.lower()], name


def _wait_seconds(params: dict[str, Any], cfg: dict[str, Any]) -> int:
    raw = params.get("wait_seconds", cfg.get("wait_seconds", DEFAULT_WAIT_SECONDS))
    if not isinstance(raw, int) or isinstance(raw, bool) or not 1 <= raw <= MAX_WAIT_SECONDS:
        raise InvalidInputError(
            f"wait_seconds must be a whole number between 1 and {MAX_WAIT_SECONDS}"
        )
    return raw


def _api_versions(cfg: dict[str, Any], system_name: str) -> dict[str, str]:
    versions = {k: v[1] for k, v in CRD.items()}
    raw = cfg.get("api_versions")
    if raw is None:
        return versions
    if not isinstance(raw, dict):
        raise InvalidInputError(f"{system_name} config.api_versions must be a JSON object")
    for k, v in raw.items():
        if k not in CRD or not isinstance(v, str) or not API_VERSION.match(v):
            raise InvalidInputError(
                f"{system_name} config.api_versions has invalid entry {k!r}: {v!r}"
            )
        versions[k] = v
    return versions


def _condition(obj: dict[str, Any], kind: str) -> dict[str, Any]:
    for c in (obj.get("status") or {}).get("conditions") or []:
        if isinstance(c, dict) and c.get("type") == kind:
            return c
    return {}


def _revision(obj: dict[str, Any], kind: str) -> str | None:
    status = obj.get("status") or {}
    if status.get("lastAppliedRevision"):
        return str(status["lastAppliedRevision"])
    if kind == "helmrelease":
        history = status.get("history") or []
        if history and isinstance(history[0], dict):
            ver = history[0].get("chartVersion") or history[0].get("version")
            if ver is not None:
                return str(ver)
    return None


class Kube:
    """Thin wrapper over Kubernetes CustomObjectsApi for Flux CRDs."""

    def __init__(self, api_client: client.ApiClient) -> None:
        self._custom = client.CustomObjectsApi(api_client)

    def get(
        self, group: str, version: str, namespace: str, plural: str, name: str
    ) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            self._custom.get_namespaced_custom_object(
                group, version, namespace, plural, name, _request_timeout=TIMEOUT
            ),
        )

    def patch(
        self,
        group: str,
        version: str,
        namespace: str,
        plural: str,
        name: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            self._custom.patch_namespaced_custom_object(
                group, version, namespace, plural, name, body, _request_timeout=TIMEOUT
            ),
        )


class FluxAppsExecutor:
    """Executes approved `flux.reconcile`, `flux.suspend` and `flux.resume` requests."""

    def __init__(
        self,
        kubeconfig: str | None,
        api: Callable[[dict[str, Any]], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._kubeconfig = kubeconfig
        self._api = api or self._default_api
        self._sleep = sleep

    def _default_api(self, plan: dict[str, Any]) -> Kube:
        if plan.get("in_cluster"):
            cfg = client.Configuration()
            config.load_incluster_config(client_configuration=cfg)  # type: ignore[no-untyped-call]
            return Kube(client.ApiClient(cfg))
        api: client.ApiClient = config.new_client_from_config(  # type: ignore[no-untyped-call]
            config_file=self._kubeconfig, context=plan.get("context")
        )
        return Kube(api)

    def plan(self, grant: Grant) -> dict[str, Any]:
        action = grant.scope["action"]
        if action not in PARAMS:
            raise InvalidInputError(f"the Flux connector does not support {action}")
        params = grant.scope.get("params") or {}
        if not isinstance(params, dict):
            raise InvalidInputError("params must be a JSON object")
        extra = set(params) - PARAMS[action]
        if extra:
            raise InvalidInputError(f"{action} does not accept params: {', '.join(sorted(extra))}")

        cfg = grant.system_config
        namespace = namespace_for(grant)
        versions = _api_versions(cfg, grant.system_name)

        parsed = sorted({parse_resource(r) for r in grant.scope["resources"]})
        allowed_raw = cfg.get("resources")
        if allowed_raw is not None:
            if not is_name_list(allowed_raw) or not allowed_raw:
                raise InvalidInputError(
                    f"config.resources on {grant.system_name} must be a list of Flux resources"
                )
            allowed = {parse_resource(r) for r in allowed_raw}
            outside = [f"{k}/{n}" for k, n in parsed if (k, n) not in allowed]
            if outside:
                raise InvalidInputError(
                    f"resource(s) {', '.join(outside)} are not allowed on {grant.system_name}"
                )

        reconcile = True
        if action == "flux.resume":
            raw_rec = params.get("reconcile", True)
            if not isinstance(raw_rec, bool):
                raise InvalidInputError("params.reconcile must be true or false")
            reconcile = raw_rec

        return {
            "mode": "run",
            "action": action,
            "namespace": namespace,
            "resources": [{"kind": k, "name": n} for k, n in parsed],
            "api_versions": versions,
            "reconcile": reconcile,
            "wait_seconds": _wait_seconds(params, cfg),
            "in_cluster": bool(cfg.get("in_cluster")),
            "context": cfg.get("context"),
        }

    def issue(self, grant: Grant, plan: dict[str, Any]) -> Credential:
        raise InvalidInputError("Flux requests are run by Weirkey; no credentials are issued")

    def revoke(self, plan: dict[str, Any]) -> None:
        return None

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        try:
            api = self._api(plan)
        except Exception as exc:
            raise ExecutorError(f"Kubernetes request failed: {type(exc).__name__}") from None

        action = plan["action"]
        namespace = plan["namespace"]
        versions = plan["api_versions"]
        results: list[dict[str, Any]] = []
        skipped: list[str] = []

        for item in plan["resources"]:
            kind, name = item["kind"], item["name"]
            ref = f"{kind}/{name}"
            if grant.cancelled():
                skipped.append(ref)
                continue
            group, _, plural = CRD[kind]
            version = versions[kind]
            if action == "flux.reconcile":
                results.append(
                    self._reconcile(api, grant, plan, group, version, namespace, plural, kind, name)
                )
            elif action == "flux.suspend":
                results.append(self._suspend(api, group, version, namespace, plural, kind, name))
            else:
                results.append(
                    self._resume(api, grant, plan, group, version, namespace, plural, kind, name)
                )

        out: dict[str, Any] = {"action": action, "namespace": namespace, "resources": results}
        if skipped:
            out["skipped"] = skipped
        return out

    def _get(
        self, api: Any, group: str, version: str, namespace: str, plural: str, kind: str, name: str
    ) -> dict[str, Any]:
        try:
            return cast(dict[str, Any], api.get(group, version, namespace, plural, name))
        except ApiException as exc:
            if exc.status == 404:
                raise ExecutorError(f"Flux {kind}/{name} not found in {namespace}") from None
            raise ExecutorError(f"Kubernetes get {kind}/{name} failed ({exc.status})") from None
        except Exception as exc:
            raise ExecutorError(f"Kubernetes request failed: {type(exc).__name__}") from None

    def _patch(
        self,
        api: Any,
        group: str,
        version: str,
        namespace: str,
        plural: str,
        kind: str,
        name: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            return cast(dict[str, Any], api.patch(group, version, namespace, plural, name, body))
        except ApiException as exc:
            raise ExecutorError(f"Kubernetes patch {kind}/{name} failed ({exc.status})") from None
        except Exception as exc:
            raise ExecutorError(f"Kubernetes request failed: {type(exc).__name__}") from None

    def _deadline(self, grant: Grant, plan: dict[str, Any]) -> float:
        remaining = max(0.0, (grant.expires_at + RUN_GRACE - utcnow()).total_seconds())
        return time.monotonic() + min(float(plan["wait_seconds"]), remaining)

    def _reconcile(
        self,
        api: Any,
        grant: Grant,
        plan: dict[str, Any],
        group: str,
        version: str,
        namespace: str,
        plural: str,
        kind: str,
        name: str,
    ) -> dict[str, Any]:
        current = self._get(api, group, version, namespace, plural, kind, name)
        if (current.get("spec") or {}).get("suspend") is True:
            raise ExecutorError(f"Flux {kind}/{name} is suspended; resume it before reconciling")
        requested_at = datetime.now(UTC).isoformat()
        patched = self._patch(
            api,
            group,
            version,
            namespace,
            plural,
            kind,
            name,
            {"metadata": {"annotations": {REQUESTED_AT: requested_at}}},
        )
        return self._wait_ready(
            api, grant, plan, group, version, namespace, plural, kind, name, requested_at, patched
        )

    def _suspend(
        self,
        api: Any,
        group: str,
        version: str,
        namespace: str,
        plural: str,
        kind: str,
        name: str,
    ) -> dict[str, Any]:
        self._get(api, group, version, namespace, plural, kind, name)
        self._patch(api, group, version, namespace, plural, kind, name, {"spec": {"suspend": True}})
        return {"resource": f"{kind}/{name}", "suspended": True}

    def _resume(
        self,
        api: Any,
        grant: Grant,
        plan: dict[str, Any],
        group: str,
        version: str,
        namespace: str,
        plural: str,
        kind: str,
        name: str,
    ) -> dict[str, Any]:
        self._get(api, group, version, namespace, plural, kind, name)
        body: dict[str, Any] = {"spec": {"suspend": False}}
        requested_at: str | None = None
        if plan["reconcile"]:
            requested_at = datetime.now(UTC).isoformat()
            body["metadata"] = {"annotations": {REQUESTED_AT: requested_at}}
        patched = self._patch(api, group, version, namespace, plural, kind, name, body)
        if not requested_at:
            return {"resource": f"{kind}/{name}", "suspended": False}
        out = self._wait_ready(
            api, grant, plan, group, version, namespace, plural, kind, name, requested_at, patched
        )
        out["suspended"] = False
        return out

    def _wait_ready(
        self,
        api: Any,
        grant: Grant,
        plan: dict[str, Any],
        group: str,
        version: str,
        namespace: str,
        plural: str,
        kind: str,
        name: str,
        requested_at: str,
        initial: dict[str, Any],
    ) -> dict[str, Any]:
        deadline = self._deadline(grant, plan)
        generation = (initial.get("metadata") or {}).get("generation")
        obj = initial
        while True:
            status = obj.get("status") or {}
            handled = status.get("lastHandledReconcileAt") == requested_at
            cond = _condition(obj, "Ready")
            cond_status = cond.get("status")
            obs_gen = cond.get("observedGeneration")
            gen_ok = generation is None or obs_gen is None or obs_gen >= generation
            if handled and gen_ok and cond_status in ("True", "False"):
                if cond_status == "False":
                    reason = cond.get("reason") or "NotReady"
                    if reason not in TRANSIENT_REASONS:
                        msg = str(cond.get("message") or reason)[:500]
                        raise ExecutorError(f"Flux {kind}/{name} failed ({reason}): {msg}")
                else:
                    return {
                        "resource": f"{kind}/{name}",
                        "ready": True,
                        "revision": _revision(obj, kind),
                        "reason": cond.get("reason"),
                        "message": cond.get("message"),
                    }
            if grant.cancelled() or time.monotonic() >= deadline:
                return {
                    "resource": f"{kind}/{name}",
                    "ready": False,
                    "revision": _revision(obj, kind),
                    "reason": cond.get("reason"),
                    "message": cond.get("message"),
                }
            self._sleep(POLL_SECONDS)
            obj = self._get(api, group, version, namespace, plural, kind, name)
