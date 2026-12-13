"""`weirkey terraform plan|apply|run`: the Weirkey step in an Atlantis workflow or CI job.

The step plans only what Weirkey approved, has Weirkey check the plan, and applies that saved
plan only if Weirkey allows it. It reads WEIRKEY_API_URL and WEIRKEY_RUNNER_TOKEN, and finds
its branch and commit in the variables Atlantis or the CI system sets. Atlantis
runs `plan` and `apply` in its two phases; a CI job runs both at once with `run`.
"""

import json
import os
import subprocess
from typing import Annotated, Any, NoReturn

import httpx
import typer

app = typer.Typer(help="The Weirkey step in an Atlantis workflow or CI pipeline.")

RunOpt = Annotated[
    str | None, typer.Option("--run", envvar="WEIRKEY_RUN_ID", help="Weirkey run ID (CI).")
]
WorkspaceOpt = Annotated[
    str | None,
    typer.Option(
        "--workspace",
        envvar="WEIRKEY_WORKSPACE",
        help="With --run: the directory Weirkey started the pipeline for.",
    ),
]
ProjectOpt = Annotated[
    str | None, typer.Option("--project", envvar="PROJECT_NAME", help="Atlantis project.")
]
BranchOpt = Annotated[
    str | None,
    typer.Option(
        "--branch",
        envvar=[
            "HEAD_BRANCH_NAME",
            "GITHUB_REF_NAME",
            "CI_COMMIT_REF_NAME",
            "BITBUCKET_BRANCH",
            "CIRCLE_BRANCH",
            "BUILD_SOURCEBRANCH",
            "BRANCH_NAME",
            "CODEBUILD_SOURCE_VERSION",
            "BUILDKITE_BRANCH",
        ],
    ),
]
CommitOpt = Annotated[
    str | None,
    typer.Option(
        "--commit",
        envvar=[
            "HEAD_COMMIT",
            "GITHUB_SHA",
            "CI_COMMIT_SHA",
            "BITBUCKET_COMMIT",
            "CIRCLE_SHA1",
            "BUILD_SOURCEVERSION",
            "GIT_COMMIT",
            "CODEBUILD_RESOLVED_SOURCE_VERSION",
        ],
    ),
]
PlanfileOpt = Annotated[str, typer.Option("--planfile", envvar="PLANFILE")]
UrlOpt = Annotated[
    str | None,
    typer.Option(
        "--url",
        envvar=[
            "WEIRKEY_PIPELINE_URL",
            "CI_JOB_URL",
            "BUILD_URL",
            "CODEBUILD_BUILD_URL",
            "BUILDKITE_BUILD_URL",
        ],
        help="This job's URL, for evidence.",
    ),
]
TerraformOpt = Annotated[
    str | None,
    typer.Option(
        "--terraform",
        envvar="WEIRKEY_TERRAFORM",
        help="terraform or tofu; default: the Atlantis project's version, else terraform.",
    ),
]


SECRETS = {"WEIRKEY_RUNNER_TOKEN", "WEIRKEY_TOKEN"}


def _fail(message: str) -> NoReturn:
    typer.echo(f"weirkey: {message}", err=True)
    raise typer.Exit(1)


def make_http() -> httpx.Client:
    token = os.environ.get("WEIRKEY_RUNNER_TOKEN")
    if not token:
        _fail("set WEIRKEY_RUNNER_TOKEN to the Weirkey server's runner token")
    url = os.environ.get("WEIRKEY_API_URL", "http://localhost:8000")
    return httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=60)


def _call(http: httpx.Client, path: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        resp = http.post(path, json=body)
    except httpx.HTTPError as exc:
        _fail(f"could not reach Weirkey: {exc}")
    if not resp.is_success:
        try:
            detail = resp.json().get("detail", resp.text)
        except (ValueError, AttributeError):
            detail = resp.text
        _fail(f"{resp.status_code}: {detail}")
    doc: dict[str, Any] = resp.json()
    return doc


def _claim(
    http: httpx.Client,
    run: str | None,
    project: str | None,
    branch: str | None,
    directory: str | None = None,
    commit: str | None = None,
) -> dict[str, Any]:
    if branch:
        branch = branch.removeprefix("refs/heads/")  # Azure DevOps gives the full ref
    if run:
        body = {"run_id": run, "branch": branch, "workspace": directory}
        return _call(http, "/v1/terraform/runs/claim", body)
    owner, name = os.environ.get("BASE_REPO_OWNER"), os.environ.get("BASE_REPO_NAME")
    if not (owner and name and project):
        _fail("pass --run, or run inside an Atlantis project (no PROJECT_NAME set)")
    body = {
        "runner": "atlantis",
        "repository": f"{owner}/{name}",
        "project": project,
        "branch": branch,
        "pull_num": os.environ.get("PULL_NUM"),
        "commit": commit,
    }
    head_owner, head_name = os.environ.get("HEAD_REPO_OWNER"), os.environ.get("HEAD_REPO_NAME")
    if head_owner and head_name:
        body["head_repository"] = f"{head_owner}/{head_name}"
    return _call(http, "/v1/terraform/runs/claim", body)


def _binary(terraform: str | None) -> str:
    """The binary Atlantis installed for the project (e.g. terraform1.9.8), as its own steps use."""
    if terraform:
        return terraform
    version = os.environ.get("ATLANTIS_TERRAFORM_VERSION")
    if not version:
        return "terraform"
    return f"{os.environ.get('ATLANTIS_TERRAFORM_DISTRIBUTION') or 'terraform'}{version}"


def _atlantis_workspace() -> str | None:
    """Atlantis's Terraform workspace. Jenkins also sets WORKSPACE, to its checkout path."""
    return os.environ.get("WORKSPACE") if os.environ.get("BASE_REPO_OWNER") else None


def _env() -> dict[str, str]:
    """Atlantis's project workspace, whatever workspace the checkout was left in.

    Weirkey's tokens stay out: providers, modules and `external` programs see the environment.

    `default` is left unset: Atlantis doesn't select it either, and a `cloud` block naming its
    own workspace rejects TF_WORKSPACE=default.
    """
    env = {k: v for k, v in os.environ.items() if k not in SECRETS}
    workspace = _atlantis_workspace()
    if workspace not in (None, "", "default") and "TF_WORKSPACE" not in env:
        env["TF_WORKSPACE"] = workspace
    return env


def _terraform(*args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603
            args, check=False, text=True, capture_output=capture, env=_env()
        )
    except OSError as exc:
        _fail(f"could not run {args[0]}: {exc}")


def _resource_changes(plan_json: dict[str, Any]) -> list[dict[str, Any]]:
    """Addresses and actions only: planned values, which may hold secrets, stay here."""
    out = []
    for rc in plan_json.get("resource_changes") or []:
        change = rc.get("change", {})
        entry: dict[str, Any] = {
            "address": rc["address"],
            "change": {"actions": change.get("actions", [])},
        }
        if change.get("importing") is not None:
            entry["change"]["importing"] = {}
        if rc.get("previous_address"):
            entry["previous_address"] = rc["previous_address"]
        out.append(entry)
    return out


def _plan(
    http: httpx.Client,
    claimed: dict[str, Any],
    planfile: str,
    commit: str | None,
    terraform: str,
    url: str | None,
) -> dict[str, Any]:
    rid, action = claimed["id"], claimed["action"]
    args = [terraform, "plan", "-input=false", f"-out={planfile}"]
    args += ["-destroy"] if action == "terraform.destroy" else []
    args += [f"-target={t}" for t in claimed["targets"]]
    workspace = _atlantis_workspace()
    if workspace and os.path.isfile(f"env/{workspace}.tfvars"):
        # Atlantis's own plan step uses this file too.
        args += ["-var-file", f"env/{workspace}.tfvars"]
    if _terraform(*args).returncode != 0:
        failed = {"commit": commit, "ok": False, "detail": "terraform plan failed"}
        _call(http, f"/v1/terraform/runs/{rid}/result", failed)
        _fail("terraform plan failed")
    shown = _terraform(terraform, "show", "-json", planfile, capture=True)
    if shown.returncode != 0:
        failed = {"commit": commit, "ok": False, "detail": "terraform show failed"}
        _call(http, f"/v1/terraform/runs/{rid}/result", failed)
        _fail(f"terraform show failed: {shown.stderr.strip()}")
    report = {
        "commit": commit,
        "url": url,
        "resource_changes": _resource_changes(json.loads(shown.stdout)),
    }
    verdict = _call(http, f"/v1/terraform/runs/{rid}/plan", report)
    if verdict["state"] == "refused":
        _fail(f"Weirkey refused this plan: {verdict['detail']}")
    for c in verdict["changes"] or []:
        typer.echo(f"weirkey: {'+'.join(c['actions'])} {c['address']}")
    typer.echo(
        f"weirkey: plan accepted for {action}"
        + ("; apply may proceed" if verdict["apply"] else "; it will not be applied")
    )
    return verdict


def _apply(http: httpx.Client, rid: str, planfile: str, commit: str | None, terraform: str) -> None:
    started = _call(http, f"/v1/terraform/runs/{rid}/apply", {"commit": commit})
    code = _terraform(terraform, "apply", "-input=false", planfile).returncode
    result = {"commit": commit, "ok": code == 0, "apply_token": started["apply_token"]}
    if code != 0:
        result["detail"] = f"terraform apply exited {code}"
    _call(http, f"/v1/terraform/runs/{rid}/result", result)
    if code != 0:
        raise typer.Exit(code)


@app.command()
def plan(
    planfile: PlanfileOpt,
    run: RunOpt = None,
    directory: WorkspaceOpt = None,
    project: ProjectOpt = None,
    branch: BranchOpt = None,
    commit: CommitOpt = None,
    terraform: TerraformOpt = None,
    url: UrlOpt = None,
) -> None:
    """Plan only the approved addresses, then have Weirkey check the plan."""
    terraform = _binary(terraform)
    with make_http() as http:
        claimed = _claim(http, run, project, branch, directory, commit)
        _plan(http, claimed, planfile, commit, terraform, url)


@app.command()
def apply(
    planfile: PlanfileOpt,
    run: RunOpt = None,
    directory: WorkspaceOpt = None,
    project: ProjectOpt = None,
    branch: BranchOpt = None,
    commit: CommitOpt = None,
    terraform: TerraformOpt = None,
) -> None:
    """Apply the checked plan, only if Weirkey still allows it, and report the outcome."""
    terraform = _binary(terraform)
    with make_http() as http:
        _apply(
            http,
            _claim(http, run, project, branch, directory, commit)["id"],
            planfile,
            commit,
            terraform,
        )


@app.command("run")
def run_(
    run: RunOpt = None,
    directory: WorkspaceOpt = None,
    branch: BranchOpt = None,
    commit: CommitOpt = None,
    planfile: Annotated[str, typer.Option("--planfile", envvar="PLANFILE")] = "weirkey.tfplan",
    terraform: TerraformOpt = None,
    url: UrlOpt = None,
) -> None:
    """Plan, have Weirkey check the plan and apply it if Weirkey allows (a CI job's step)."""
    terraform = _binary(terraform)
    if not run:
        _fail("pass --run or set WEIRKEY_RUN_ID to the run Weirkey started this pipeline for")
    with make_http() as http:
        claimed = _claim(http, run, None, branch, directory)
        verdict = _plan(http, claimed, planfile, commit, terraform, url)
        if verdict["apply"]:
            _apply(http, claimed["id"], planfile, commit, terraform)
