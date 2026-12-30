"""Cloud resources through GitOps: Weirkey commits the approved object, and Argo CD applies it.

A system of kind `ack`, `aso`, `kcc` or `crossplane` with `config.gitops` never writes to the
cluster. Weirkey commits the object's manifest to a Weirkey-owned directory of the GitOps
repository (or removes it), asks Argo CD to sync only that object, and then reads the cluster
until the controller reports the outcome, as without GitOps. Its Kubernetes identity needs only
get on those types.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from weirkey_server.errors import ExecutorError, InvalidInputError

GIT_TIMEOUT = 120  # seconds per git command
HTTP_TIMEOUT = 30.0
REFRESH_TIMEOUT = 90.0  # Argo CD's refresh waits for the controller to reconcile
PUSH_ATTEMPTS = 3
REPO = re.compile(r"^https://[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9_.~/-]+$")
BRANCH = re.compile(r"^(?!.*\.\.)(?!.*//)[A-Za-z0-9_][A-Za-z0-9_./-]{0,254}(?<![./])$")
DIRECTORY = re.compile(r"^(?!.*\.\.)(?!.*//)[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}(?<!/)$")
APP = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
FAILED_PHASES = {"Failed", "Error"}
ASKPASS = """#!/bin/sh
case "$1" in
  Username*) printf '%s\\n' "$WEIRKEY_GIT_USERNAME" ;;
  *) printf '%s\\n' "$WEIRKEY_GIT_TOKEN" ;;
esac
"""


def parse_config(name: str, cfg: Any) -> dict[str, Any]:
    """The system's `config.gitops`, checked."""
    if not isinstance(cfg, dict) or set(cfg) - {"repo", "branch", "path", "argocd"}:
        raise InvalidInputError(
            f"{name} config.gitops takes repo, branch, path and argocd; see the README"
        )
    repo, branch, path = cfg.get("repo"), cfg.get("branch", "main"), cfg.get("path")
    if not isinstance(repo, str) or not REPO.match(repo) or ".." in repo:
        raise InvalidInputError(f"{name} config.gitops.repo must be an https:// Git URL")
    if not isinstance(branch, str) or not BRANCH.match(branch):
        raise InvalidInputError(f"{name} has an invalid config.gitops.branch")
    if not isinstance(path, str) or not DIRECTORY.match(path):
        raise InvalidInputError(
            f"{name} config.gitops.path must be a directory in the repository, like "
            "clusters/prod/weirkey"
        )
    argocd = cfg.get("argocd")
    if not isinstance(argocd, dict) or set(argocd) - {"application", "app_namespace"}:
        raise InvalidInputError(f"{name} config.gitops.argocd takes application and app_namespace")
    app, app_ns = argocd.get("application"), argocd.get("app_namespace")
    if not isinstance(app, str) or not APP.match(app):
        raise InvalidInputError(f"{name} needs config.gitops.argocd.application")
    if app_ns is not None and (not isinstance(app_ns, str) or not APP.match(app_ns)):
        raise InvalidInputError(f"{name} has an invalid config.gitops.argocd.app_namespace")
    return {
        "repo": repo,
        "branch": branch,
        "path": path,
        "argocd": {"application": app, "app_namespace": app_ns},
    }


def ours(manifest: str, labels: dict[str, str]) -> bool:
    """Whether a manifest in the repository is one Weirkey wrote."""
    try:
        found = json.loads(manifest)["metadata"].get("labels") or {}
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
    return isinstance(found, dict) and all(found.get(k) == v for k, v in labels.items())


class GitRepo:
    """Commits one file at a time with the git CLI, over HTTPS with a token."""

    def __init__(self, token: str | None, username: str, author: str, email: str) -> None:
        self._token, self._username = token, username
        self._author, self._email = author, email

    @property
    def ready(self) -> bool:
        return bool(self._token)

    def change(
        self,
        repo: str,
        branch: str,
        path: str,
        content: str | Callable[[str | None], str] | None,
        message: str,
        owned: Callable[[str], bool],
    ) -> tuple[str, bool]:
        """Write `content` to `path` (or remove it, for None) and push to `branch`.

        Returns the branch's commit holding the change, and whether the file was there before.
        A file that `owned` rejects is never changed.
        """
        with tempfile.TemporaryDirectory(prefix="weirkey-git-") as tmp:
            askpass = Path(tmp, "askpass")
            askpass.write_text(ASKPASS)
            askpass.chmod(0o700)
            # The token goes to git through the environment, never on a command line.
            env = {
                **os.environ,
                "GIT_ASKPASS": str(askpass),
                "GIT_TERMINAL_PROMPT": "0",
                "WEIRKEY_GIT_USERNAME": self._username,
                "WEIRKEY_GIT_TOKEN": self._token or "",
                "HOME": tmp,
            }
            for _ in range(PUSH_ATTEMPTS):
                work = Path(tmp, "repo")
                shutil.rmtree(work, ignore_errors=True)
                _git(
                    env,
                    tmp,
                    "clone",
                    "--quiet",
                    "--depth",
                    "1",
                    "--single-branch",
                    "--branch",
                    branch,
                    "--",
                    repo,
                    str(work),
                )
                target = work / path
                # The repository's own symlinks must not take a write outside the checkout.
                real = Path(os.path.realpath(target))
                if not real.is_relative_to(Path(os.path.realpath(work))) or target.is_symlink():
                    raise ExecutorError(f"{path} in the GitOps repository is a symlink; refusing")
                existed = target.is_file()
                if target.exists() and not existed:
                    raise ExecutorError(f"{path} in the GitOps repository isn't a file; refusing")
                current = target.read_text() if existed else None
                if current is not None and not owned(current):
                    raise ExecutorError(
                        f"{path} in the GitOps repository was not written by Weirkey; refusing "
                        "to change it"
                    )
                desired = content(current) if callable(content) else content
                if current == desired:
                    return _git(env, work, "rev-parse", "HEAD").strip(), existed
                if desired is None:
                    _git(env, work, "rm", "--quiet", "--", path)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(desired)
                    _git(env, work, "add", "--", path)
                _git(
                    env,
                    work,
                    "-c",
                    f"user.name={self._author}",
                    "-c",
                    f"user.email={self._email}",
                    "commit",
                    "--quiet",
                    "--no-verify",
                    "-m",
                    message,
                )
                try:
                    _git(env, work, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
                except ExecutorError:
                    continue  # most likely someone else pushed first; start again from theirs
                return _git(env, work, "rev-parse", "HEAD").strip(), existed
        raise ExecutorError(f"couldn't push to {branch} of the GitOps repository")


def _git(env: dict[str, str], cwd: str | Path, *args: str) -> str:
    try:
        done = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        raise ExecutorError("git isn't installed where Weirkey runs") from None
    except subprocess.TimeoutExpired:
        raise ExecutorError(f"git {args[0]} timed out") from None
    if done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        detail = lines[-1][:300] if lines else str(done.returncode)
        raise ExecutorError(f"git {args[0]} failed: {detail}")
    return done.stdout


def _same_repo(a: str, b: str) -> bool:
    def norm(url: str) -> str:
        url = url.strip().rstrip("/").removesuffix(".git")
        scheme, sep, rest = url.partition("://")
        host, _, path = rest.partition("/")
        return f"{scheme.lower()}{sep}{host.lower()}/{path}"

    return norm(a) == norm(b)


class ArgoCd:
    """Just the Applications API calls a GitOps change needs."""

    def __init__(
        self, url: str | None, token: str | None, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._url = (url or "").rstrip("/")
        self._token = token
        self._transport = transport

    @property
    def ready(self) -> bool:
        return bool(self._url and self._token)

    def _send(
        self,
        method: str,
        app: dict[str, Any],
        path: str = "",
        body: dict[str, Any] | None = None,
        timeout: float = HTTP_TIMEOUT,
        **params: str,
    ) -> httpx.Response:
        if app["app_namespace"]:
            params["appNamespace"] = app["app_namespace"]
        url = f"{self._url}/api/v1/applications/{app['application']}{path}"
        headers = {"Authorization": f"Bearer {self._token or ''}"}
        try:
            with httpx.Client(timeout=timeout, transport=self._transport) as http:
                return http.request(method, url, params=params, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ExecutorError(f"Argo CD request failed: {type(exc).__name__}") from None

    def get(self, app: dict[str, Any], refresh: bool = False) -> dict[str, Any]:
        if refresh:
            resp = self._send("GET", app, timeout=REFRESH_TIMEOUT, refresh="normal")
            if resp.status_code == 504:
                # The refresh happened or is queued; Argo CD only gave up waiting for it.
                resp = self._send("GET", app)
        else:
            resp = self._send("GET", app)
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Argo CD refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"Argo CD has no application {app['application']}")
        if resp.status_code != 200:
            raise ExecutorError(f"Argo CD didn't return the application: {_message(resp)}")
        doc = resp.json()
        if not isinstance(doc, dict):
            raise ExecutorError("Argo CD returned something other than an application")
        return doc

    def check(self, doc: dict[str, Any], repo: str, path: str) -> tuple[bool, int | None]:
        """Whether the application deploys `path` of `repo`.

        Returns whether it syncs itself, and the matching source's position (from 1) in a
        multi-source application.
        """
        spec = doc.get("spec") or {}
        name = doc.get("metadata", {}).get("name")
        many = bool(spec.get("sources"))
        sources = spec.get("sources") or ([spec["source"]] if spec.get("source") else [])
        for position, source in enumerate(sources, 1):
            if source.get("ref") and not source.get("path"):
                continue  # only lends its files (e.g. Helm values) to other sources
            base = str(source.get("path") or ".").strip("/")
            inside = base in ("", ".") or path.startswith(f"{base}/")
            if not (_same_repo(str(source.get("repoURL") or ""), repo) and inside):
                continue
            # Weirkey's files are in subdirectories, which only a recursive directory app reads.
            directory = source.get("directory")
            plain = all(source.get(k) is None for k in ("helm", "kustomize", "plugin", "chart"))
            if not (plain and isinstance(directory, dict) and directory.get("recurse") is True):
                raise ExecutorError(
                    f"Argo CD application {name} must read {source.get('path') or '.'} as a "
                    "plain directory with directory.recurse: true, or it won't deploy "
                    "Weirkey's files"
                )
            automated = (spec.get("syncPolicy") or {}).get("automated")
            auto = isinstance(automated, dict) and automated.get("enabled") is not False
            return auto, position if many else None
        raise ExecutorError(f"Argo CD application {name} doesn't deploy {path} of {repo}")

    def sync(
        self,
        app: dict[str, Any],
        resource: dict[str, str],
        revision: str | None,
        prune: bool,
        position: int | None = None,
    ) -> bool:
        """Sync only `resource`; False when another operation is still running."""
        body: dict[str, Any] = {
            "name": app["application"],
            "prune": prune,
            "resources": [resource],
        }
        if app["app_namespace"]:
            body["appNamespace"] = app["app_namespace"]
        if revision and position:
            body["sourcePositions"], body["revisions"] = [position], [revision]
        elif revision:
            body["revision"] = revision
        resp = self._send("POST", app, "/sync", body)
        if resp.status_code == 200:
            return True
        message = _message(resp)
        if "already in progress" in message:
            return False
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Argo CD refused to sync ({resp.status_code}): {message}")
        raise ExecutorError(f"Argo CD didn't sync ({resp.status_code}): {message}")

    def sync_app(
        self,
        app: dict[str, Any],
        revision: str | None = None,
        prune: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any] | None:
        """Sync an entire Application; None when another operation is still running."""
        body: dict[str, Any] = {
            "name": app["application"],
            "prune": prune,
            "dryRun": dry_run,
        }
        if app["app_namespace"]:
            body["appNamespace"] = app["app_namespace"]
        if revision:
            body["revision"] = revision
        resp = self._send("POST", app, "/sync", body)
        if resp.status_code == 200:
            doc = resp.json()
            return doc if isinstance(doc, dict) else {}
        message = _message(resp)
        if "already in progress" in message:
            return None
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Argo CD refused to sync ({resp.status_code}): {message}")
        raise ExecutorError(f"Argo CD didn't sync ({resp.status_code}): {message}")

    def rollback(
        self,
        app: dict[str, Any],
        history_id: int,
        prune: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any] | None:
        """Roll back an Application to `history_id`; None when another operation is running."""
        body: dict[str, Any] = {
            "name": app["application"],
            "id": history_id,
            "prune": prune,
            "dryRun": dry_run,
        }
        if app["app_namespace"]:
            body["appNamespace"] = app["app_namespace"]
        resp = self._send("POST", app, "/rollback", body)
        if resp.status_code == 200:
            doc = resp.json()
            return doc if isinstance(doc, dict) else {}
        message = _message(resp)
        if "already in progress" in message:
            return None
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Argo CD refused to roll back ({resp.status_code}): {message}")
        raise ExecutorError(f"Argo CD didn't roll back ({resp.status_code}): {message}")


def sync_failure(doc: dict[str, Any], revision: str, resource: dict[str, str]) -> str | None:
    """Argo CD's message, if its sync of `revision` failed."""
    op = (doc.get("status") or {}).get("operationState") or {}
    result = op.get("syncResult") or {}
    synced = [result.get("revision"), *(result.get("revisions") or [])]
    if op.get("phase") not in FAILED_PHASES or revision not in synced:
        return None
    for res in result.get("resources") or []:
        if all(res.get(k) == v for k, v in resource.items()) and res.get("message"):
            return str(res["message"])[:500]
    return str(op.get("message") or op.get("phase"))[:500]


def _message(resp: httpx.Response) -> str:
    try:
        doc = resp.json()
        return str(doc.get("message") or doc.get("error") or "")[:300]
    except (ValueError, AttributeError):
        return resp.text[:300]
