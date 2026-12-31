import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from weirkey_server.controllers import AckExecutor
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.gitops import ArgoCd, GitRepo

from .test_controllers import BUCKETS, MINE, SPEC, FakeCluster, fake, grant, ready  # noqa: F401

URL = "https://git.example.com/acme/gitops.git"
FILE = f"clusters/prod/weirkey/cloud/{BUCKETS}/logs.json"
GITOPS = {
    "repo": URL,
    "branch": "main",
    "path": "clusters/prod/weirkey",
    "argocd": {"application": "cloud"},
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A bare repository that the GitOps URL points at."""
    bare = tmp_path / "gitops.git"
    seed = tmp_path / "seed"
    git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", str(bare))
    git(tmp_path, "init", "--quiet", "--initial-branch=main", str(seed))
    (seed / "clusters/prod").mkdir(parents=True)
    (seed / "clusters/prod/kustomization.yaml").write_text("resources: []\n")
    git(seed, "add", ".")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "seed")
    git(seed, "push", "--quiet", str(bare), "main")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{bare}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", URL)
    return bare


def commits(bare: Path) -> int:
    return int(git(bare, "rev-list", "--count", "main"))


class FakeArgo:
    """Argo CD's Applications API; a sync applies the repository's file to the fake cluster."""

    def __init__(self, cluster: FakeCluster, bare: Path) -> None:
        self.cluster, self.bare = cluster, bare
        self.app: dict[str, Any] = {
            "metadata": {"name": "cloud"},
            "spec": {
                "source": {
                    "repoURL": URL,
                    "path": "clusters/prod",
                    "targetRevision": "main",
                    "directory": {"recurse": True},
                }
            },
            "status": {},
        }
        self.syncs: list[dict[str, Any]] = []
        self.refreshed = 0
        self.busy = 0
        self.fail: str | None = None
        self.applies = True
        self.ignored: dict[str, Any] = {}

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer argo-token"
        assert req.url.path.startswith("/api/v1/applications/cloud")
        if req.method == "GET":
            self.refreshed += req.url.params.get("refresh") == "normal"
            return httpx.Response(200, json=self.app)
        body = json.loads(req.content)
        if self.busy:
            self.busy -= 1
            return httpx.Response(400, json={"message": "another operation is already in progress"})
        self.syncs.append(body)
        rev = body.get("revision") or (body.get("revisions") or [None])[0]
        rev = rev or git(self.bare, "rev-parse", "main")
        if self.fail:
            res = {**body["resources"][0], "status": "SyncFailed", "message": self.fail}
            self.app["status"]["operationState"] = {
                "phase": "Failed",
                "message": "one or more objects failed to apply",
                "syncResult": {"revision": rev, "resources": [res]},
            }
            return httpx.Response(200, json=self.app)
        if not self.applies:
            return httpx.Response(200, json=self.app)
        try:
            doc = json.loads(git(self.bare, "show", f"{rev}:{FILE}"))
        except subprocess.CalledProcessError:
            if body["prune"]:
                self.cluster.objects.pop("logs", None)
        else:
            live = (self.cluster.objects.get("logs") or {}).get("spec") or {}
            doc["spec"].update({k: live[k] for k in self.ignored if k in live})
            self.cluster.patch_namespaced_custom_object(
                "",
                "",
                "",
                "",
                "logs",
                doc,
                field_manager="weirkey",
                _content_type="application/apply-patch+yaml",
                _preload_content=False,
            )
        return httpx.Response(200, json=self.app)


@pytest.fixture
def argo(fake: FakeCluster, remote: Path) -> FakeArgo:  # noqa: F811
    fake.react = ready
    return FakeArgo(fake, remote)


def executor(argo: FakeArgo, **kw: Any) -> AckExecutor:
    return AckExecutor(
        api_client=lambda cfg: object(),  # type: ignore[arg-type, return-value]
        sleep=lambda s: None,
        git=kw.get("git", GitRepo("git-token", "x-access-token", "Weirkey", "w@example.com")),
        argocd=kw.get(
            "argocd",
            ArgoCd("https://argocd.example.com", "argo-token", httpx.MockTransport(argo.handler)),
        ),
    )


def gitops_grant(action: str = "aws.apply", wait: int = 600, **cfg: Any) -> Any:
    system = {
        "namespace": "cloud",
        "kinds": [BUCKETS],
        "gitops": {**GITOPS, **cfg},
        "wait_seconds": wait,
    }
    params = {"spec": SPEC} if action == "aws.apply" else {}
    return grant(action=action, params=params, system_config=system)


def run(argo: FakeArgo, action: str = "aws.apply", wait: int = 600, **kw: Any) -> dict[str, Any]:
    ex, g = executor(argo, **kw), gitops_grant(action, wait)
    return ex.run(g, ex.plan(g))


def test_apply_commits_the_approved_object_and_syncs_only_it(argo: FakeArgo) -> None:
    out = run(argo)["resources"][f"{BUCKETS}/logs"]
    head = git(argo.bare, "rev-parse", "main")
    assert out["commit"] == head and out["ready"] is True and out["path"] == FILE
    manifest = json.loads(git(argo.bare, "show", f"main:{FILE}"))
    assert manifest["spec"] == SPEC and manifest["metadata"]["labels"] == MINE["labels"]
    assert manifest["kind"] == "Bucket" and manifest["metadata"]["namespace"] == "cloud"
    assert "Weirkey request" in git(argo.bare, "log", "-1", "--format=%B", "main")
    resource = {"group": "s3.services.k8s.aws", "kind": "Bucket", "name": "logs"}
    assert argo.syncs == [
        {
            "name": "cloud",
            "prune": False,
            "resources": [{**resource, "namespace": "cloud"}],
            "revision": head,
        }
    ]
    assert argo.refreshed == 1
    assert argo.cluster.objects["logs"]["spec"] == SPEC


def test_an_app_that_syncs_itself_gets_no_revision(argo: FakeArgo) -> None:
    argo.app["spec"]["syncPolicy"] = {"automated": {"prune": True}}
    run(argo)
    assert "revision" not in argo.syncs[0]


def test_unchanged_object_makes_no_new_commit(argo: FakeArgo) -> None:
    run(argo)
    before = commits(argo.bare)
    run(argo)
    assert commits(argo.bare) == before and len(argo.syncs) == 2


def test_delete_removes_the_file_and_prunes_only_that_object(argo: FakeArgo) -> None:
    run(argo)
    out = run(argo, "aws.delete")["resources"][f"{BUCKETS}/logs"]
    assert out["deleted"] is True
    assert FILE not in git(argo.bare, "ls-tree", "-r", "--name-only", "main")
    assert argo.syncs[-1]["prune"] is True and argo.syncs[-1]["resources"][0]["name"] == "logs"
    assert "logs" not in argo.cluster.objects


def test_a_delete_without_the_required_policy_is_refused_before_committing(
    argo: FakeArgo,
) -> None:
    run(argo)
    before, syncs = commits(argo.bare), len(argo.syncs)
    ex, g = executor(argo), gitops_grant("aws.delete")
    ex.explicit_annotations = {"example.com/delete-policy": "keep"}
    with pytest.raises(ExecutorError, match="delete-policy annotation"):
        ex.run(g, ex.plan(g))
    assert commits(argo.bare) == before and len(argo.syncs) == syncs
    assert "logs" in argo.cluster.objects


def test_delete_of_something_that_never_existed(argo: FakeArgo) -> None:
    before = commits(argo.bare)
    out = run(argo, "aws.delete")["resources"][f"{BUCKETS}/logs"]
    assert out["already_gone"] is True and commits(argo.bare) == before and not argo.syncs


def test_files_weirkey_did_not_write_are_left_alone(argo: FakeArgo, tmp_path: Path) -> None:
    work = tmp_path / "other"
    git(tmp_path, "clone", "--quiet", str(argo.bare), str(work))
    (work / FILE).parent.mkdir(parents=True)
    (work / FILE).write_text(json.dumps({"metadata": {"name": "logs"}, "spec": {}}))
    git(work, "add", ".")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "hand")
    git(work, "push", "--quiet", "origin", "main")
    before = commits(argo.bare)
    with pytest.raises(ExecutorError, match="not written by Weirkey"):
        run(argo)
    assert commits(argo.bare) == before and not argo.syncs


def test_gitops_custom_managed_labels_adopt_existing_file(argo: FakeArgo, tmp_path: Path) -> None:
    work = tmp_path / "existing"
    git(tmp_path, "clone", "--quiet", str(argo.bare), str(work))
    (work / FILE).parent.mkdir(parents=True)
    (work / FILE).write_text(
        json.dumps(
            {
                "metadata": {
                    "name": "logs",
                    "labels": {"team": "payments", "env": "prod"},
                    "annotations": {"services.k8s.aws/deletion-policy": "retain"},
                },
                "spec": {},
            }
        )
    )
    git(work, "add", ".")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "seed")
    git(work, "push", "--quiet", "origin", "main")

    ex = executor(argo)
    wrong = grant(
        system_config={
            "namespace": "cloud",
            "kinds": [BUCKETS],
            "gitops": GITOPS,
            "managed_labels": {"team": "other"},
        }
    )
    before = commits(argo.bare)
    with pytest.raises(ExecutorError, match="not written by Weirkey"):
        ex.run(wrong, ex.plan(wrong))
    assert commits(argo.bare) == before and not argo.syncs

    matching = grant(
        system_config={
            "namespace": "cloud",
            "kinds": [BUCKETS],
            "gitops": GITOPS,
            "managed_labels": {"team": "payments"},
        }
    )
    out = ex.run(matching, ex.plan(matching))
    assert out["resources"][f"{BUCKETS}/logs"]["ready"] is True
    assert len(argo.syncs) == 1
    committed = json.loads(git(argo.bare, "show", f"main:{FILE}"))
    assert committed["metadata"]["labels"] == {"team": "payments", "env": "prod"}
    assert committed["metadata"]["annotations"]["services.k8s.aws/deletion-policy"] == "retain"


def test_gitops_refuses_manifest_annotated_to_skip_apply(argo: FakeArgo, tmp_path: Path) -> None:
    from weirkey_server.controllers import AsoExecutor

    rg = "resourcegroups.resources.azure.com"
    path = f"clusters/prod/weirkey/cloud/{rg}/logs.json"
    work = tmp_path / "paused"
    git(tmp_path, "clone", "--quiet", str(argo.bare), str(work))
    (work / path).parent.mkdir(parents=True)
    (work / path).write_text(
        json.dumps(
            {
                "metadata": {
                    "name": "logs",
                    "labels": {"team": "payments"},
                    "annotations": {"serviceoperator.azure.com/reconcile-policy": "skip"},
                },
                "spec": {},
            }
        )
    )
    git(work, "add", ".")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "seed")
    git(work, "push", "--quiet", "origin", "main")

    argo.cluster.group, argo.cluster.plural, argo.cluster.kind = (
        "resources.azure.com",
        "resourcegroups",
        "ResourceGroup",
    )
    ex = AsoExecutor(
        api_client=lambda cfg: object(),  # type: ignore[arg-type, return-value]
        sleep=lambda s: None,
        git=GitRepo("git-token", "x-access-token", "Weirkey", "w@example.com"),
        argocd=ArgoCd(
            "https://argocd.example.com", "argo-token", httpx.MockTransport(argo.handler)
        ),
    )
    g = grant(
        action="azure.apply",
        resources=[f"{rg}/logs"],
        params={"spec": {"location": "eastus"}},
        system_config={
            "namespace": "cloud",
            "kinds": [rg],
            "gitops": GITOPS,
            "managed_labels": {"team": "payments"},
        },
    )
    before = commits(argo.bare)
    with pytest.raises(ExecutorError, match="won't apply its spec"):
        ex.run(g, ex.plan(g))
    assert commits(argo.bare) == before and not argo.syncs


def test_live_objects_weirkey_did_not_create_are_refused_before_committing(
    argo: FakeArgo,
) -> None:
    argo.cluster.objects["logs"] = {"metadata": {"name": "logs", "uid": "u", "generation": 1}}
    before = commits(argo.bare)
    with pytest.raises(ExecutorError, match="not created by Weirkey"):
        run(argo)
    assert commits(argo.bare) == before


@pytest.mark.parametrize(
    "source",
    [
        {"repoURL": "https://git.example.com/acme/other.git", "path": "clusters/prod"},
        {"repoURL": URL, "path": "clusters/staging"},
        {"repoURL": URL, "path": "clusters/prod/weirkey/cloud/x"},
    ],
)
def test_an_app_that_does_not_deploy_the_directory_is_refused(
    argo: FakeArgo, source: dict[str, str]
) -> None:
    argo.app["spec"]["source"] = source
    before = commits(argo.bare)
    with pytest.raises(ExecutorError, match="doesn't deploy"):
        run(argo)
    assert commits(argo.bare) == before


def test_multi_source_apps_and_url_spelling(argo: FakeArgo) -> None:
    argo.app["spec"] = {
        "sources": [
            {"repoURL": "https://charts.example.com", "chart": "x"},
            {"repoURL": URL, "ref": "values"},
            {
                "repoURL": "https://GIT.example.com/acme/gitops/",
                "path": ".",
                "directory": {"recurse": True},
            },
        ]
    }
    out = run(argo)["resources"][f"{BUCKETS}/logs"]
    assert out["ready"] is True
    sync = argo.syncs[0]
    assert sync["sourcePositions"] == [3] and sync["revisions"] == [out["commit"]]
    assert "revision" not in sync


def test_a_multi_source_failure_is_found_in_revisions(argo: FakeArgo) -> None:
    argo.app["spec"] = {"sources": [{"repoURL": URL, "path": ".", "directory": {"recurse": True}}]}
    argo.fail = "denied"
    with pytest.raises(ExecutorError, match="denied"):
        run(argo)


@pytest.mark.parametrize(
    "source",
    [
        {"repoURL": URL, "path": "clusters/prod"},
        {"repoURL": URL, "path": "clusters/prod", "directory": {"recurse": False}},
        {"repoURL": URL, "path": "clusters/prod", "kustomize": {}},
        {"repoURL": URL, "path": "clusters/prod", "helm": {}, "directory": {"recurse": True}},
    ],
)
def test_an_app_that_would_not_read_weirkeys_files_is_refused(
    argo: FakeArgo, source: dict[str, Any]
) -> None:
    argo.app["spec"]["source"] = source
    before = commits(argo.bare)
    with pytest.raises(ExecutorError, match=r"directory.recurse: true"):
        run(argo)
    assert commits(argo.bare) == before


@pytest.mark.parametrize(
    ("automated", "revision"),
    [({}, False), ({"enabled": True}, False), ({"enabled": False}, True), (None, True)],
)
def test_auto_sync_detection(argo: FakeArgo, automated: Any, revision: bool) -> None:
    argo.app["spec"]["syncPolicy"] = {"automated": automated}
    run(argo)
    assert ("revision" in argo.syncs[0]) is revision


def test_a_stale_live_object_is_not_taken_for_the_new_spec(argo: FakeArgo) -> None:
    run(argo)
    # The new spec drops a field, so the old live object still holds every approved field.
    ex = executor(argo)
    g = gitops_grant(wait=0)
    plan = ex.plan(g)
    plan["spec"] = {"name": SPEC["name"]}
    argo.applies = False
    out = ex.run(g, plan)["resources"][f"{BUCKETS}/logs"]
    assert out["ready"] is False


def test_a_failed_sync_fails_the_request_with_argos_message(argo: FakeArgo) -> None:
    argo.fail = 'admission webhook denied "Bucket"'
    with pytest.raises(ExecutorError, match="Argo CD couldn't sync .*admission webhook denied"):
        run(argo)


def test_a_failure_of_an_older_revision_is_not_ours(argo: FakeArgo) -> None:
    argo.applies = False
    argo.app["status"]["operationState"] = {
        "phase": "Failed",
        "message": "old",
        "syncResult": {"revision": "0" * 40},
    }
    out = run(argo, wait=0)["resources"][f"{BUCKETS}/logs"]
    assert out["ready"] is False


def test_a_running_operation_delays_the_sync(argo: FakeArgo) -> None:
    argo.busy = 2
    assert run(argo)["resources"][f"{BUCKETS}/logs"]["ready"] is True
    assert len(argo.syncs) == 1


def test_a_rejected_push_is_retried_from_the_new_head(argo: FakeArgo) -> None:
    hook = argo.bare / "hooks/pre-receive"
    marker = argo.bare / "rejected-once"
    hook.write_text(f'#!/bin/sh\n[ -e "{marker}" ] && exit 0\ntouch "{marker}"\nexit 1\n')
    hook.chmod(0o755)
    run(argo)
    assert marker.exists() and FILE in git(argo.bare, "ls-tree", "-r", "--name-only", "main")


def test_symlinks_in_the_repository_cannot_redirect_the_write(
    argo: FakeArgo, tmp_path: Path
) -> None:
    work = tmp_path / "other"
    git(tmp_path, "clone", "--quiet", str(argo.bare), str(work))
    (work / "clusters/prod/weirkey").symlink_to(tmp_path)
    git(work, "add", ".")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "link")
    git(work, "push", "--quiet", "origin", "main")
    with pytest.raises(ExecutorError, match="symlink"):
        run(argo)
    assert not (tmp_path / "cloud").exists()


def test_the_git_token_reaches_git_only_through_askpass(
    argo: FakeArgo, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    real = subprocess.run

    def spy(cmd: list[str], **kw: Any) -> Any:
        if "env" in kw:  # Weirkey's own git calls, not the fakes'
            calls.append(cmd)
            assert kw["env"]["WEIRKEY_GIT_TOKEN"] == "git-token"
        return real(cmd, **kw)

    monkeypatch.setattr("weirkey_server.gitops.subprocess.run", spy)
    run(argo)
    assert calls and not any("git-token" in arg for cmd in calls for arg in cmd)


def test_still_syncing_when_the_wait_ends(argo: FakeArgo) -> None:
    argo.applies = False
    out = run(argo, wait=0)["resources"][f"{BUCKETS}/logs"]
    assert out["ready"] is False and out["commit"] == git(argo.bare, "rev-parse", "main")


def test_not_set_up(argo: FakeArgo) -> None:
    with pytest.raises(ExecutorError, match="WEIRKEY_GITOPS_TOKEN"):
        run(argo, git=GitRepo(None, "x", "W", "w@example.com"))
    with pytest.raises(ExecutorError, match="WEIRKEY_ARGOCD_URL"):
        run(argo, argocd=ArgoCd(None, "t"))


def test_argo_refusals(argo: FakeArgo) -> None:
    def deny(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "permission denied"})

    with pytest.raises(ExecutorError, match="refused the token"):
        run(argo, argocd=ArgoCd("https://argocd.example.com", "t", httpx.MockTransport(deny)))


@pytest.mark.parametrize(
    ("cfg", "match"),
    [
        ({"repo": "git@github.com:acme/gitops.git"}, "https://"),
        ({"repo": "https://user:pw@git.example.com/a.git"}, "https://"),
        ({"branch": "main..x"}, "branch"),
        ({"path": "../etc"}, "directory"),
        ({"path": "/abs"}, "directory"),
        ({"argocd": {}}, "application"),
        ({"argocd": {"application": "Cloud"}}, "application"),
        ({"argocd": {"application": "cloud", "project": "x"}}, "app_namespace"),
        ({"extra": 1}, "takes repo"),
    ],
)
def test_gitops_config_is_checked(cfg: dict[str, Any], match: str) -> None:
    ex = AckExecutor(api_client=lambda c: object())  # type: ignore[arg-type, return-value]
    with pytest.raises(InvalidInputError, match=match):
        ex.plan(gitops_grant(**cfg))


def test_the_plan_records_the_gitops_target() -> None:
    ex = AckExecutor(api_client=lambda c: object())  # type: ignore[arg-type, return-value]
    plan = ex.plan(gitops_grant(argocd={"application": "cloud", "app_namespace": "teams"}))
    assert plan["gitops"]["repo"] == URL
    assert plan["gitops"]["argocd"] == {"application": "cloud", "app_namespace": "teams"}


def test_a_field_argo_cd_left_unchanged_is_not_ready(argo: FakeArgo) -> None:
    run(argo)
    ex = executor(argo)
    g = gitops_grant(wait=0)
    plan = ex.plan(g)
    plan["spec"] = {**SPEC, "name": "acme-logs-2"}
    argo.ignored = {"name": True}
    out = ex.run(g, plan)["resources"][f"{BUCKETS}/logs"]
    assert out["ready"] is False


def test_an_approved_null_the_api_server_dropped_still_counts_as_applied(argo: FakeArgo) -> None:
    executor_ = executor(argo)
    g = gitops_grant()
    plan = executor_.plan(g)
    plan["spec"] = {**SPEC, "versioning": None}
    out = executor_.run(g, plan)["resources"][f"{BUCKETS}/logs"]
    assert out["ready"] is True


@pytest.mark.parametrize("action", ["gcp.apply", "gcp.delete"])
@pytest.mark.parametrize(
    "bad_annotations",
    [
        {"cnrm.cloud.google.com/project-id": "other-proj"},
        {
            "cnrm.cloud.google.com/project-id": "acme-staging",
            "cnrm.cloud.google.com/folder-id": "12345",
        },
    ],
)
def test_gitops_kcc_refuses_out_of_project_manifest_in_git(
    argo: FakeArgo, action: str, bad_annotations: dict[str, str]
) -> None:
    from weirkey_server.controllers import KccExecutor

    kcc_buckets = "storagebuckets.storage.cnrm.cloud.google.com"
    custom = {"team": "payments"}
    kcc_file = f"clusters/prod/weirkey/cloud/{kcc_buckets}/logs.json"
    git_repo = GitRepo("t", "weirkey", "Weirkey", "weirkey@example.com")
    git_repo.change(
        URL,
        "main",
        kcc_file,
        json.dumps(
            {
                "apiVersion": "storage.cnrm.cloud.google.com/v1beta1",
                "kind": "StorageBucket",
                "metadata": {
                    "name": "logs",
                    "namespace": "cloud",
                    "labels": custom,
                    "annotations": bad_annotations,
                },
                "spec": {"location": "US"},
            }
        ),
        "seed",
        lambda _: True,
    )
    before = commits(argo.bare)
    argo.cluster.group = "storage.cnrm.cloud.google.com"
    argo.cluster.plural = "storagebuckets"
    argo.cluster.kind = "StorageBucket"
    ex = KccExecutor(
        api_client=lambda cfg: object(),  # type: ignore[arg-type, return-value]
        git=git_repo,
        argocd=ArgoCd(
            "https://argocd.example.com", "argo-token", httpx.MockTransport(argo.handler)
        ),
        sleep=lambda s: None,
    )
    g = grant(
        action=action,
        resources=[f"{kcc_buckets}/logs"],
        params={"spec": {"location": "US"}} if action == "gcp.apply" else {},
        system_config={
            "namespace": "cloud",
            "annotations": {"cnrm.cloud.google.com/project-id": "acme-staging"},
            "kinds": [kcc_buckets],
            "gitops": GITOPS,
            "managed_labels": custom,
        },
    )
    plan = ex.plan(g)
    with pytest.raises(ExecutorError, match="not scoped to project acme-staging"):
        ex.run(g, plan)
    assert commits(argo.bare) == before
