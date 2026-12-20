"""Kubernetes executor.

Restarts and scaling are run by Weirkey itself: RBAC can't limit a deployment patch to the
restart annotation or the approved replica count, so a token for them would allow far more
than was approved.

Read access (logs) gets one ServiceAccount, Role and RoleBinding per request, plus a bound token.
The Role grants only the verbs an action needs, on only the named objects. Revoking deletes all
three objects; Kubernetes then rejects the token even if it has not expired yet.

The ServiceAccount lives in an access namespace when one is set, so Weirkey needs no right to
create tokens in the target namespaces, where it could mint one for any ServiceAccount there.
The RoleBinding in the target namespace names it across namespaces.
"""

import base64
import json
import logging
import math
import re
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Credential, Grant, is_name_list, runs_itself
from weirkey_server.models import utcnow

LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
KINDS = {
    "deployment": "deployment",
    "deployments": "deployment",
    "deploy": "deployment",
    "deployment.apps": "deployment",
    "deployments.apps": "deployment",
    "pod": "pod",
    "pods": "pod",
    "po": "pod",
}
MIN_TOKEN_SECONDS = 600  # the API server rejects shorter TokenRequests
TIMEOUT = 10  # seconds per Kubernetes API call, so a stalled cluster can't hang the sweeper
MANAGED_BY = {"app.kubernetes.io/managed-by": "weirkey"}
RUN_ACTIONS = {"kubernetes.rollout_restart", "kubernetes.scale"}
RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"  # what `kubectl rollout restart` sets
log = logging.getLogger(__name__)


def _rule(group: str, resource: str, verbs: list[str], names: list[str]) -> dict[str, Any]:
    return {"api_groups": [group], "resources": [resource], "verbs": verbs, "resource_names": names}


def parse_resource(ref: str) -> tuple[str, str]:
    kind, sep, name = ref.partition("/")
    if not sep or kind.lower() not in KINDS or not NAME.match(name):
        raise InvalidInputError(f"unsupported Kubernetes resource {ref!r}; use deployment/<name>")
    return KINDS[kind.lower()], name


def _names(resources: list[tuple[str, str]], kind: str, action: str) -> list[str]:
    wrong = [f"{k}/{n}" for k, n in resources if k != kind]
    if wrong:
        raise InvalidInputError(f"{action} only applies to {kind}s, not {', '.join(wrong)}")
    return sorted({n for _, n in resources})


def rules_for(action: str, resources: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """RBAC rules for an action. Pod-log rules are completed at issue time with live pod names."""
    if action == "kubernetes.pods.logs":
        pods = sorted({n for k, n in resources if k == "pod"})
        return [_rule("", "pods", ["get"], pods), _rule("", "pods/log", ["get"], pods)]
    raise InvalidInputError(f"the Kubernetes executor does not support {action}")


def replicas_for(grant: Grant) -> int:
    n = grant.scope.get("params", {}).get("replicas")
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise InvalidInputError("kubernetes.scale needs params.replicas, a whole number >= 0")
    return n


def namespace_for(grant: Grant) -> str:
    """The system's namespace, or one from `namespaces` if the request names it.

    Policy judges a request by its system, so a request may never leave the namespaces that
    system was registered with.
    """
    default = grant.system_config.get("namespace") or "default"
    ns = grant.scope.get("params", {}).get("namespace") or default
    if not isinstance(ns, str) or not LABEL.match(ns):
        raise InvalidInputError(f"invalid namespace {ns!r}")
    allowed = grant.system_config.get("namespaces")
    if allowed is None:
        allowed = [default]
    elif not is_name_list(allowed):
        raise InvalidInputError(f"config.namespaces on {grant.system_name} must be a list of names")
    if ns not in allowed:
        raise InvalidInputError(f"namespace {ns!r} is not allowed on {grant.system_name}")
    return ns


def _api_error(what: str, exc: ApiException) -> ExecutorError:
    return ExecutorError(f"Kubernetes refused to {what}: {exc.status} {exc.reason}")


def access_namespace_for(grant: Grant, in_cluster_default: str | None, ns: str) -> str:
    """Where the request's ServiceAccount goes: the system's `access_namespace`, else the
    in-cluster default (for systems with `in_cluster`), else the target namespace."""
    access = grant.system_config.get("access_namespace")
    if access is None and grant.system_config.get("in_cluster"):
        access = in_cluster_default
    access = access or ns
    if not isinstance(access, str) or not LABEL.match(access):
        raise InvalidInputError(f"invalid access namespace {access!r}")
    return access


class KubernetesExecutor:
    def __init__(
        self,
        kubeconfig: str | None = None,
        api_client: Callable[[dict[str, Any]], client.ApiClient] | None = None,
        access_namespace: str | None = None,
    ) -> None:
        self._kubeconfig = kubeconfig
        self._api_client = api_client or self._default_client
        self._access_namespace = access_namespace

    def _default_client(self, system_config: dict[str, Any]) -> client.ApiClient:
        if system_config.get("in_cluster"):
            cfg = client.Configuration()
            config.load_incluster_config(client_configuration=cfg)  # type: ignore[no-untyped-call]
            return client.ApiClient(cfg)
        api: client.ApiClient = config.new_client_from_config(  # type: ignore[no-untyped-call]
            config_file=self._kubeconfig, context=system_config.get("context")
        )
        return api

    def plan(self, grant: Grant) -> dict[str, Any]:
        resources = [parse_resource(r) for r in grant.scope["resources"]]
        action = grant.scope["action"]
        if action in RUN_ACTIONS:
            plan: dict[str, Any] = {
                "executor": "kubernetes",
                "mode": "run",
                "action": action,
                "namespace": namespace_for(grant),
                "system_config": {k: grant.system_config.get(k) for k in ("context", "in_cluster")},
                "deployments": _names(resources, "deployment", action),
            }
            if action == "kubernetes.scale":
                plan["replicas"] = replicas_for(grant)
            return plan
        ns = namespace_for(grant)
        return {
            "executor": "kubernetes",
            "namespace": ns,
            "service_account": f"weirkey-{grant.request_id}",
            "service_account_namespace": access_namespace_for(grant, self._access_namespace, ns),
            "system_config": {k: grant.system_config.get(k) for k in ("context", "in_cluster")},
            "rules": rules_for(action, resources),
            "log_deployments": (
                sorted({n for k, n in resources if k == "deployment"})
                if action == "kubernetes.pods.logs"
                else []
            ),
        }

    def issue(self, grant: Grant, plan: dict[str, Any]) -> Credential:
        api = self._client(plan)
        try:
            rules = self._resolve_logs(api, plan)
            self._create(api, plan, rules)
            pods = tuple(f"pod/{name}" for name in rules[0]["resource_names"])
            return replace(self._token(api, grant, plan), resources=pods)
        except Exception as exc:
            self._cleanup(api, plan)
            if isinstance(exc, ExecutorError):
                raise
            raise ExecutorError(f"Kubernetes request failed: {exc}") from exc

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        api = self._client(plan)
        apps = client.AppsV1Api(api)
        ns = plan["namespace"]
        done: dict[str, Any] = {}
        for i, name in enumerate(plan["deployments"]):
            if grant.cancelled():
                # Leaves a partial change, recorded exactly; the rest was never started.
                return {
                    "namespace": ns,
                    "deployments": done,
                    "cancelled": True,
                    "not_started": plan["deployments"][i:],
                }
            try:
                if plan["action"] == "kubernetes.scale":
                    done[name] = self._scale(apps, ns, name, plan["replicas"])
                else:
                    done[name] = self._restart(apps, ns, name)
            except Exception as exc:
                what = f"; already changed: {', '.join(done)}" if done else ""
                if isinstance(exc, ExecutorError):
                    raise ExecutorError(f"{exc.detail}{what}") from exc
                if isinstance(exc, ApiException):
                    raise ExecutorError(
                        f"Kubernetes refused to change deployment {name}: "
                        f"{exc.status} {exc.reason}{what}"
                    ) from exc
                raise ExecutorError(f"Kubernetes request failed: {exc}{what}") from exc
        return {"namespace": ns, "deployments": done}

    def _restart(self, apps: client.AppsV1Api, ns: str, name: str) -> dict[str, Any]:
        current: Any = apps.read_namespaced_deployment(name, ns, _request_timeout=TIMEOUT)
        if current.spec.paused:
            # Kubernetes would accept the annotation but roll nothing out until it is resumed.
            raise ExecutorError(f"deployment {name} is paused; resume it before restarting")
        at = utcnow().isoformat()
        body = {"spec": {"template": {"metadata": {"annotations": {RESTARTED_AT: at}}}}}
        apps.patch_namespaced_deployment(name, ns, body, _request_timeout=TIMEOUT)
        return {"restarted_at": at}

    def _scale(self, apps: client.AppsV1Api, ns: str, name: str, replicas: int) -> dict[str, Any]:
        before: Any = apps.read_namespaced_deployment_scale(name, ns, _request_timeout=TIMEOUT)
        apps.patch_namespaced_deployment_scale(
            name, ns, {"spec": {"replicas": replicas}}, _request_timeout=TIMEOUT
        )
        return {"replicas_before": before.spec.replicas, "replicas": replicas}

    def revoke(self, plan: dict[str, Any]) -> None:
        if runs_itself(plan):
            return  # nothing was handed out
        api = self._client(plan)
        try:
            self._delete(api, plan)
        except ExecutorError:
            raise
        except Exception as exc:
            raise ExecutorError(f"Kubernetes request failed: {exc}") from exc

    def _cleanup(self, api: client.ApiClient, plan: dict[str, Any]) -> None:
        try:
            self._delete(api, plan)
        except Exception:
            log.exception("could not clean up %s; the sweeper will retry", plan["service_account"])

    def _client(self, plan: dict[str, Any]) -> client.ApiClient:
        try:
            return self._api_client(plan.get("system_config") or {})
        except Exception as exc:
            raise ExecutorError(f"cannot load Kubernetes credentials: {exc}") from exc

    def _resolve_logs(self, api: client.ApiClient, plan: dict[str, Any]) -> list[dict[str, Any]]:
        rules: list[dict[str, Any]] = plan["rules"]
        if not plan["log_deployments"]:
            return rules
        ns = plan["namespace"]
        apps, core = client.AppsV1Api(api), client.CoreV1Api(api)
        pods = set(rules[0]["resource_names"])
        for name in plan["log_deployments"]:
            try:
                dep: Any = apps.read_namespaced_deployment(name, ns, _request_timeout=TIMEOUT)
                selector = label_selector(dep.spec.selector)
                sets: Any = apps.list_namespaced_replica_set(
                    ns, label_selector=selector, _request_timeout=TIMEOUT
                ).items
                found: Any = core.list_namespaced_pod(
                    ns, label_selector=selector, _request_timeout=TIMEOUT
                ).items
            except ApiException as exc:
                raise _api_error(f"read deployment {name}", exc) from exc
            # Labels can overlap other workloads; only pods the deployment owns count.
            owned_sets = {rs.metadata.uid for rs in sets if _controlled_by(rs, {dep.metadata.uid})}
            owned = [p.metadata.name for p in found if _controlled_by(p, owned_sets)]
            if not selector or not owned:
                raise ExecutorError(f"deployment {name} has no pods to read logs from")
            pods.update(owned)
        names = sorted(pods)
        return [{**r, "resource_names": names} for r in rules]

    def _create(
        self, api: client.ApiClient, plan: dict[str, Any], rules: list[dict[str, Any]]
    ) -> None:
        ns, name, sa_ns = plan["namespace"], plan["service_account"], _sa_namespace(plan)
        if any(not r["resource_names"] for r in rules):
            # An empty resourceNames list means every object of that type.
            raise ExecutorError("refusing to grant access without naming the objects")
        meta = client.V1ObjectMeta(name=name, namespace=ns, labels=MANAGED_BY)
        sa_meta = client.V1ObjectMeta(name=name, namespace=sa_ns, labels=MANAGED_BY)
        core, rbac = client.CoreV1Api(api), client.RbacAuthorizationV1Api(api)
        try:
            try:
                core.create_namespaced_service_account(
                    sa_ns, client.V1ServiceAccount(metadata=sa_meta), _request_timeout=TIMEOUT
                )
            except ApiException as exc:
                raise _api_error(f"create a ServiceAccount in namespace {sa_ns}", exc) from exc
            role_rules = [client.V1PolicyRule(**r) for r in rules]
            rbac.create_namespaced_role(
                ns, client.V1Role(metadata=meta, rules=role_rules), _request_timeout=TIMEOUT
            )
            binding = client.V1RoleBinding(
                metadata=meta,
                role_ref=client.V1RoleRef(
                    api_group="rbac.authorization.k8s.io", kind="Role", name=name
                ),
                subjects=[client.RbacV1Subject(kind="ServiceAccount", name=name, namespace=sa_ns)],
            )
            rbac.create_namespaced_role_binding(ns, binding, _request_timeout=TIMEOUT)
        except ApiException as exc:
            raise _api_error(f"create access in namespace {ns}", exc) from exc

    def _token(self, api: client.ApiClient, grant: Grant, plan: dict[str, Any]) -> Credential:
        ns, name = plan["namespace"], plan["service_account"]
        sa_ns = _sa_namespace(plan)
        seconds = math.ceil((grant.expires_at - utcnow()).total_seconds())
        if seconds <= 0:
            raise ExecutorError("the approval window has already ended")
        spec = client.V1TokenRequestSpec(
            audiences=[], expiration_seconds=max(seconds, MIN_TOKEN_SECONDS)
        )
        try:
            resp = client.CoreV1Api(api).create_namespaced_service_account_token(
                name,
                sa_ns,
                client.AuthenticationV1TokenRequest(spec=spec),
                _request_timeout=TIMEOUT,
            )
        except ApiException as exc:
            raise _api_error("issue a token", exc) from exc
        status = resp.status
        if status is None or not status.token or status.expiration_timestamp is None:
            raise ExecutorError("Kubernetes returned an empty token")
        # Never report a lifetime past the approval: revocation ends the token at expires_at.
        expires_at = min(status.expiration_timestamp, grant.expires_at)
        server = grant.system_config.get("server") or api.configuration.host
        return Credential(
            kind="kubeconfig",
            secret=kubeconfig(server, api.configuration, ns, name, status.token),
            expires_at=expires_at,
        )

    def _delete(self, api: client.ApiClient, plan: dict[str, Any]) -> None:
        ns, name = plan["namespace"], plan["service_account"]
        core, rbac = client.CoreV1Api(api), client.RbacAuthorizationV1Api(api)
        deletes = (
            (rbac.delete_namespaced_role_binding, ns),
            (rbac.delete_namespaced_role, ns),
            (core.delete_namespaced_service_account, _sa_namespace(plan)),
        )
        for delete, where in deletes:
            try:
                delete(name, where, _request_timeout=TIMEOUT)
            except ApiException as exc:
                if exc.status != 404:
                    raise _api_error(f"revoke access in namespace {where}", exc) from exc


def _sa_namespace(plan: dict[str, Any]) -> str:
    # Plans made before access namespaces existed kept the ServiceAccount in the target namespace.
    sa_ns: str = plan.get("service_account_namespace") or plan["namespace"]
    return sa_ns


def label_selector(selector: client.V1LabelSelector) -> str:
    parts = [f"{k}={v}" for k, v in sorted((selector.match_labels or {}).items())]
    for e in selector.match_expressions or []:
        values = ",".join(e.values or [])
        parts.append(
            {
                "In": f"{e.key} in ({values})",
                "NotIn": f"{e.key} notin ({values})",
                "Exists": e.key,
                "DoesNotExist": f"!{e.key}",
            }[e.operator]
        )
    return ",".join(parts)


def _controlled_by(obj: Any, owner_uids: set[Any]) -> bool:
    refs = (obj.metadata.owner_references or []) if obj.metadata else []
    return any(r.controller and r.uid in owner_uids for r in refs)


def kubeconfig(
    server: str, cfg: client.Configuration, namespace: str, user: str, token: str
) -> str:
    cluster: dict[str, Any] = {"server": server}
    if cfg.ssl_ca_cert:
        with open(cfg.ssl_ca_cert, "rb") as f:
            cluster["certificate-authority-data"] = base64.b64encode(f.read()).decode()
    elif not cfg.verify_ssl:
        cluster["insecure-skip-tls-verify"] = True
    doc = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [{"name": "weirkey", "cluster": cluster}],
        "users": [{"name": user, "user": {"token": token}}],
        "contexts": [
            {
                "name": "weirkey",
                "context": {"cluster": "weirkey", "user": user, "namespace": namespace},
            }
        ],
        "current-context": "weirkey",
    }
    return json.dumps(doc, indent=2) + "\n"
