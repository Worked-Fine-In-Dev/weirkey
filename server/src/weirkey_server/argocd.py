"""Argo CD connector: approved syncs and rollbacks of Argo CD Applications.

Argo CD holds the cluster credentials and renders Helm charts, Kustomize overlays, or plain
manifests from Git. Weirkey never hands out Argo CD tokens; it triggers `sync` or `rollback`
on the approved Application itself, checking the system's Application allowlist, optional
Argo CD project boundary, and optional revision/prune rules first.
"""

import re
import time
from collections.abc import Callable
from typing import Any

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import RUN_GRACE, Credential, Grant, is_name_list
from weirkey_server.gitops import APP, FAILED_PHASES, ArgoCd
from weirkey_server.k8s import LABEL
from weirkey_server.models import utcnow

POLL_SECONDS = 5.0
DEFAULT_WAIT_SECONDS = 600
MAX_WAIT_SECONDS = 3600
# Git SHA, branch, tag, or chart semver: no leading '-', whitespace, control chars, or '..'.
REVISION = re.compile(r"^(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/@+-]{0,199}$")
KINDS = {"application": "application", "applications": "application", "app": "application"}
PARAMS = {
    "argocd.sync": {"revision", "prune", "dry_run", "wait_seconds"},
    "argocd.rollback": {"history_id", "prune", "dry_run", "wait_seconds"},
}
TERMINAL_PHASES = {"Succeeded", *FAILED_PHASES}


def parse_resource(ref: str) -> str:
    """`application/<name>` (or `app/<name>`), returning the Application name."""
    kind, sep, name = ref.partition("/")
    if not sep or kind.lower() not in KINDS or not APP.match(name):
        raise InvalidInputError(f"unsupported Argo CD resource {ref!r}; use application/<name>")
    return name


def _bool_param(params: dict[str, Any], key: str, default: bool = False) -> bool:
    value = params.get(key, default)
    if not isinstance(value, bool):
        raise InvalidInputError(f"params.{key} must be true or false")
    return value


def _wait_seconds(params: dict[str, Any], cfg: dict[str, Any]) -> int:
    raw = params.get("wait_seconds", cfg.get("wait_seconds", DEFAULT_WAIT_SECONDS))
    if not isinstance(raw, int) or isinstance(raw, bool) or not 1 <= raw <= MAX_WAIT_SECONDS:
        raise InvalidInputError(
            f"wait_seconds must be a whole number between 1 and {MAX_WAIT_SECONDS}"
        )
    return raw


class ArgoCdExecutor:
    """Executes approved `argocd.sync` and `argocd.rollback` requests."""

    def __init__(
        self,
        argocd: ArgoCd,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._argocd = argocd
        self._sleep = sleep

    def plan(self, grant: Grant) -> dict[str, Any]:
        action = grant.scope["action"]
        if action not in PARAMS:
            raise InvalidInputError(f"the Argo CD connector does not support {action}")
        params = grant.scope.get("params") or {}
        if not isinstance(params, dict):
            raise InvalidInputError("params must be a JSON object")
        extra = set(params) - PARAMS[action]
        if extra:
            raise InvalidInputError(f"{action} does not accept params: {', '.join(sorted(extra))}")

        cfg = grant.system_config
        allowed = cfg.get("applications")
        if not is_name_list(allowed) or not allowed or not all(APP.match(a) for a in allowed):
            raise InvalidInputError(
                f"{grant.system_name} needs config.applications, "
                "a list of Argo CD Application names"
            )
        app_ns = cfg.get("app_namespace")
        if app_ns is not None and (not isinstance(app_ns, str) or not LABEL.match(app_ns)):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.app_namespace")
        project = cfg.get("project")
        if project is not None and (not isinstance(project, str) or not APP.match(project)):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.project")

        apps = sorted({parse_resource(r) for r in grant.scope["resources"]})
        outside = [a for a in apps if a not in allowed]
        if outside:
            raise InvalidInputError(
                f"application(s) {', '.join(outside)} are not allowed on {grant.system_name}"
            )

        prune = _bool_param(params, "prune", False)
        if prune and cfg.get("allow_prune") is not True:
            raise InvalidInputError(
                f"pruning is disabled on {grant.system_name}; "
                "set config.allow_prune: true to allow it"
            )
        dry_run = _bool_param(params, "dry_run", False)
        wait_seconds = _wait_seconds(params, cfg)

        plan: dict[str, Any] = {
            "mode": "run",
            "action": action,
            "applications": apps,
            "app_namespace": app_ns,
            "project": project,
            "prune": prune,
            "dry_run": dry_run,
            "wait_seconds": wait_seconds,
        }
        if action == "argocd.sync":
            rev = params.get("revision")
            if rev is not None:
                if not isinstance(rev, str) or not REVISION.match(rev):
                    raise InvalidInputError(f"invalid revision {rev!r}")
            elif cfg.get("require_revision") is True:
                raise InvalidInputError(
                    f"{grant.system_name} requires params.revision for argocd.sync"
                )
            plan["revision"] = rev
        else:
            if len(apps) != 1:
                raise InvalidInputError("argocd.rollback takes one application per request")
            history_id = params.get("history_id")
            if not isinstance(history_id, int) or isinstance(history_id, bool) or history_id < 0:
                raise InvalidInputError(
                    "argocd.rollback needs params.history_id, a whole number >= 0"
                )
            plan["history_id"] = history_id
        return plan

    def issue(self, grant: Grant, plan: dict[str, Any]) -> Credential:
        raise InvalidInputError("Argo CD requests are run by Weirkey; no credentials are issued")

    def revoke(self, plan: dict[str, Any]) -> None:
        return None

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        if not self._argocd.ready:
            raise ExecutorError("WEIRKEY_ARGOCD_URL and WEIRKEY_ARGOCD_TOKEN must be set")

        action = plan["action"]
        preflight: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for name in plan["applications"]:
            app = {"application": name, "app_namespace": plan.get("app_namespace")}
            doc = self._argocd.get(app)
            self._check_app(doc, name, plan)
            preflight.append((app, doc))

        results: list[dict[str, Any]] = []
        skipped: list[str] = []
        for idx, (app, doc) in enumerate(preflight):
            if grant.cancelled():
                skipped.append(app["application"])
                continue
            if idx > 0:
                doc = self._argocd.get(app)
                self._check_app(doc, app["application"], plan)
            if action == "argocd.sync":
                results.append(self._sync(grant, app, doc, plan))
            else:
                results.append(self._rollback(grant, app, doc, plan))

        out: dict[str, Any] = {"action": action, "applications": results}
        if skipped:
            out["skipped"] = skipped
        return out

    def _check_app(self, doc: dict[str, Any], name: str, plan: dict[str, Any]) -> None:
        project = plan.get("project")
        if project:
            actual = (doc.get("spec") or {}).get("project")
            if actual != project:
                raise ExecutorError(
                    f"Argo CD application {name} is in project {actual!r}, not {project!r}"
                )
        if (
            plan["action"] == "argocd.sync"
            and plan.get("revision")
            and (doc.get("spec") or {}).get("sources")
        ):
            raise ExecutorError(
                f"Argo CD application {name} uses multiple sources; "
                "a single params.revision cannot pin multi-source syncs"
            )

    def _deadline(self, grant: Grant, plan: dict[str, Any]) -> float:
        remaining = max(0.0, (grant.expires_at + RUN_GRACE - utcnow()).total_seconds())
        return time.monotonic() + min(float(plan["wait_seconds"]), remaining)

    def _sync(
        self,
        grant: Grant,
        app: dict[str, Any],
        doc: dict[str, Any],
        plan: dict[str, Any],
    ) -> dict[str, Any]:
        deadline = self._deadline(grant, plan)
        prior_started = ((doc.get("status") or {}).get("operationState") or {}).get("startedAt")
        started: dict[str, Any] | None = None
        while started is None:
            if grant.cancelled():
                raise ExecutorError(f"cancelled while waiting to sync {app['application']}")
            started = self._argocd.sync_app(
                app,
                revision=plan.get("revision"),
                prune=plan["prune"],
                dry_run=plan["dry_run"],
            )
            if started is not None:
                break
            if grant.cancelled():
                raise ExecutorError(f"cancelled while waiting to sync {app['application']}")
            if time.monotonic() >= deadline:
                raise ExecutorError(
                    f"Argo CD application {app['application']} still had another operation running"
                )
            self._sleep(POLL_SECONDS)

        final = self._finish(grant, app, started, prior_started, deadline)
        return _summarize(app["application"], final, plan)

    def _rollback(
        self,
        grant: Grant,
        app: dict[str, Any],
        doc: dict[str, Any],
        plan: dict[str, Any],
    ) -> dict[str, Any]:
        history_id = plan["history_id"]
        history = (doc.get("status") or {}).get("history") or []
        entry = next(
            (h for h in history if isinstance(h, dict) and h.get("id") == history_id),
            None,
        )
        if entry is None:
            raise ExecutorError(
                f"Argo CD application {app['application']} has no history entry {history_id}"
            )
        deadline = self._deadline(grant, plan)
        prior_started = ((doc.get("status") or {}).get("operationState") or {}).get("startedAt")
        started: dict[str, Any] | None = None
        while started is None:
            if grant.cancelled():
                raise ExecutorError(f"cancelled while waiting to roll back {app['application']}")
            started = self._argocd.rollback(
                app,
                history_id=history_id,
                prune=plan["prune"],
                dry_run=plan["dry_run"],
            )
            if started is not None:
                break
            if grant.cancelled():
                raise ExecutorError(f"cancelled while waiting to roll back {app['application']}")
            if time.monotonic() >= deadline:
                raise ExecutorError(
                    f"Argo CD application {app['application']} still had another operation running"
                )
            self._sleep(POLL_SECONDS)

        final = self._finish(grant, app, started, prior_started, deadline)
        out = _summarize(app["application"], final, plan)
        out["history_id"] = history_id
        return out

    def _finish(
        self,
        grant: Grant,
        app: dict[str, Any],
        started: dict[str, Any],
        prior_started: Any,
        deadline: float,
    ) -> dict[str, Any]:
        op = (started.get("status") or {}).get("operationState") or {}
        phase = op.get("phase")
        started_at = op.get("startedAt")
        is_new = prior_started is None or started_at != prior_started
        if is_new and phase in TERMINAL_PHASES:
            if phase in FAILED_PHASES:
                msg = str(op.get("message") or phase)[:500]
                raise ExecutorError(f"Argo CD {app['application']} failed: {msg}")
            return started
        return self._wait(grant, app, prior_started, deadline)

    def _wait(
        self,
        grant: Grant,
        app: dict[str, Any],
        prior_started: Any,
        deadline: float,
    ) -> dict[str, Any]:
        while True:
            doc = self._argocd.get(app)
            op = (doc.get("status") or {}).get("operationState") or {}
            phase = op.get("phase")
            started_at = op.get("startedAt")
            is_new = prior_started is None or started_at != prior_started
            if is_new and phase in TERMINAL_PHASES:
                if phase in FAILED_PHASES:
                    msg = str(op.get("message") or phase)[:500]
                    raise ExecutorError(f"Argo CD {app['application']} failed: {msg}")
                return doc
            if grant.cancelled() or time.monotonic() >= deadline:
                return doc
            self._sleep(POLL_SECONDS)


def _summarize(
    name: str,
    doc: dict[str, Any],
    plan: dict[str, Any],
    *,
    synced: bool | None = None,
) -> dict[str, Any]:
    status = doc.get("status") or {}
    op = status.get("operationState") or {}
    sync_result = op.get("syncResult") or {}
    phase = op.get("phase")
    revision = (
        sync_result.get("revision")
        or (status.get("sync") or {}).get("revision")
        or plan.get("revision")
    )
    return {
        "application": name,
        "phase": phase,
        "synced": (phase == "Succeeded") if synced is None else synced,
        "revision": revision,
        "sync_status": (status.get("sync") or {}).get("status"),
        "health": (status.get("health") or {}).get("status"),
        "prune": plan["prune"],
        "dry_run": plan["dry_run"],
    }
