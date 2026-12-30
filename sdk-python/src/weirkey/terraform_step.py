"""`weirkey terraform plan|apply|run`: the Weirkey step in an Atlantis workflow or CI job.

The step plans only what Weirkey approved, has Weirkey check the plan, and applies that saved
plan only if Weirkey allows it. It reads WEIRKEY_API_URL and the runner token, and finds
its branch and commit in the variables Atlantis or the CI system sets. Atlantis
runs `plan` and `apply` in its two phases; a CI job runs both at once with `run`.

The runner token comes from file descriptor WEIRKEY_RUNNER_TOKEN_FD, the file
WEIRKEY_RUNNER_TOKEN_FILE (removed once read) or WEIRKEY_RUNNER_TOKEN. A CI job also gets a
claim code, WEIRKEY_RUN_KEY, from Weirkey; claiming the run gives the step the run's key, which it
keeps in memory. Once Weirkey accepts a plan it may apply, the key works no more and the step gets
a one-time apply ticket for that plan file. A separate apply phase (Atlantis's, or a CI job's
`apply` step) finds the ticket beside the planfile and trades it, with the plan file's digest,
for the apply. Terraform never gets the token, the key or a usable ticket: each step removes the
ticket file before it starts Terraform, and the plan step writes it only after Terraform exits.
"""

import contextlib
import ctypes
import hashlib
import json
import os
import subprocess
import sys
from types import TracebackType
from typing import Annotated, Any, NoReturn

import httpx
import typer

from weirkey.client import DEFAULT_URL, is_safe_url, unsafe_url_message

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
RunKeyOpt = Annotated[
    str | None,
    typer.Option(
        "--run-key",
        envvar="WEIRKEY_RUN_KEY",
        help="With --run: the run key Weirkey started the pipeline with.",
        show_default=False,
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


SECRETS = {
    "WEIRKEY_RUNNER_TOKEN",
    "WEIRKEY_RUNNER_TOKEN_FD",
    "WEIRKEY_RUNNER_TOKEN_FILE",
    "WEIRKEY_RUN_KEY",
    "WEIRKEY_TOKEN",
}
PR_SET_DUMPABLE = 4


def _fail(message: str) -> NoReturn:
    typer.echo(f"weirkey: {message}", err=True)
    raise typer.Exit(1)


def _undumpable() -> None:
    """Keep other processes of this user, Terraform's among them, out of this one's memory,
    environment and file descriptors (/proc/<pid>/mem, environ, fd)."""
    if sys.platform != "linux":
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        _fail(f"could not protect the runner token: {os.strerror(ctypes.get_errno())}")


def _runner_token() -> str:
    """The runner token, gone from wherever it came from before Terraform starts."""
    if fd := os.environ.pop("WEIRKEY_RUNNER_TOKEN_FD", None):
        try:
            with os.fdopen(int(fd), encoding="utf-8") as f:
                token = f.read()
        except (OSError, ValueError) as exc:
            _fail(f"could not read the runner token from WEIRKEY_RUNNER_TOKEN_FD: {exc}")
    elif path := os.environ.pop("WEIRKEY_RUNNER_TOKEN_FILE", None):
        try:
            with open(path, encoding="utf-8") as f:
                token = f.read()
            os.unlink(path)
        except OSError as exc:
            _fail(f"could not read and remove WEIRKEY_RUNNER_TOKEN_FILE: {exc}")
    else:
        token = os.environ.pop("WEIRKEY_RUNNER_TOKEN", "")
    token = token.strip()
    if not token:
        _fail(
            "pass the Weirkey server's runner token in WEIRKEY_RUNNER_TOKEN_FD, "
            "WEIRKEY_RUNNER_TOKEN_FILE or WEIRKEY_RUNNER_TOKEN"
        )
    return token


def make_http() -> httpx.Client:
    url = os.environ.get("WEIRKEY_API_URL", DEFAULT_URL)
    if not is_safe_url(url):
        _fail(unsafe_url_message(url))
    _undumpable()
    token = _runner_token()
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


def _ticket_file(planfile: str) -> str:
    return f"{planfile}.weirkey-ticket"


def _claim(
    http: httpx.Client,
    run: str | None,
    run_key: str | None,
    project: str | None,
    branch: str | None,
    directory: str | None = None,
    commit: str | None = None,
    planfile: str | None = None,
) -> dict[str, Any]:
    """Claim the run; the result's `run_key` is the key every later call for it sends."""
    if branch:
        branch = branch.removeprefix("refs/heads/")  # Azure DevOps gives the full ref
    if run:
        # The dispatched key only claims the run, once; a plan step run again claims it with
        # the ticket the first one left.
        ticket = _saved_ticket(planfile, run)
        if not (run_key or ticket):
            _fail("pass --run-key or set WEIRKEY_RUN_KEY to the key Weirkey started the run with")
        body = {"run_id": run, "branch": branch, "workspace": directory}
        body |= {"apply_ticket": ticket[1]} if ticket else {"run_key": run_key}
        claimed = _call(http, "/v1/terraform/runs/claim", body)
        if planfile:
            # Terraform runs as this user, so the ticket leaves the disk before Terraform starts.
            _forget_ticket(planfile)
        return {**claimed, "run_key": claimed.get("run_key") or run_key}
    owner, name = os.environ.get("BASE_REPO_OWNER"), os.environ.get("BASE_REPO_NAME")
    if not (owner and name and project and planfile):
        _fail("pass --run, or run inside an Atlantis project (no PROJECT_NAME set)")
    # Atlantis's apply phase plans again, with the ticket the plan phase's step left.
    ticket = _saved_ticket(planfile)
    body = {
        "runner": "atlantis",
        "repository": f"{owner}/{name}",
        "project": project,
        "branch": branch,
        "pull_num": os.environ.get("PULL_NUM"),
        "commit": commit,
        "apply_ticket": ticket[1] if ticket else None,
    }
    head_owner, head_name = os.environ.get("HEAD_REPO_OWNER"), os.environ.get("HEAD_REPO_NAME")
    if head_owner and head_name:
        body["head_repository"] = f"{head_owner}/{head_name}"
    claimed = _call(http, "/v1/terraform/runs/claim", body)
    # Terraform runs as this user, so the ticket leaves the disk before Terraform starts.
    _forget_ticket(planfile)
    return claimed


def _saved_ticket(planfile: str | None, run: str | None = None) -> tuple[str, str] | None:
    """The run and apply ticket a plan step left beside the plan; for `run` only if it's its."""
    saved = ""
    if planfile:
        path = _ticket_file(planfile)
        with contextlib.suppress(FileNotFoundError), open(path, encoding="utf-8") as f:
            saved = f.read().strip()
    rid, _, ticket = saved.partition(" ")
    if not (rid and ticket) or (run and rid != run):
        return None
    return rid, ticket


def _save_ticket(planfile: str, run: str, ticket: str) -> None:
    """Leave the apply ticket for the apply phase; call it only once Terraform has exited."""
    # A new file, never one the checkout put there (a symlink would send the ticket elsewhere).
    _forget_ticket(planfile)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(_ticket_file(planfile), flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"{run} {ticket}")


def _forget_ticket(planfile: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(_ticket_file(planfile))


def _seal(data: bytes) -> int | None:
    """A sealed in-memory file holding `data`, which no process can change; None off Linux."""
    if not hasattr(os, "memfd_create"):
        return None
    import fcntl

    fd = os.memfd_create("weirkey-plan", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        # Linux's values, for Python builds whose fcntl lacks the names.
        add_seals = getattr(fcntl, "F_ADD_SEALS", 1033)
        seals = sum(
            getattr(fcntl, name, value)
            for name, value in [
                ("F_SEAL_SEAL", 1),
                ("F_SEAL_SHRINK", 2),
                ("F_SEAL_GROW", 4),
                ("F_SEAL_WRITE", 8),
            ]
        )
        fcntl.fcntl(fd, add_seals, seals)
    except OSError:
        os.close(fd)
        raise
    return fd


class _PlanBytes:
    """The plan file, read once: its digest, and a path where Terraform reads those same bytes.

    Terraform's providers and modules run as this user and could replace the file while
    Terraform reads it, so on Linux Terraform reads a sealed copy instead. Elsewhere it reads
    the file, and `changed` tells whether the file still has the digest once Terraform exits.
    """

    def __init__(self, planfile: str) -> None:
        with open(planfile, "rb") as f:
            data = f.read()
        self.planfile = planfile
        self.digest = hashlib.sha256(data).hexdigest()
        self.fd = _seal(data)
        self.path = planfile if self.fd is None else f"/proc/self/fd/{self.fd}"
        self.fds = () if self.fd is None else (self.fd,)

    def changed(self) -> bool:
        if self.fd is not None:
            return False
        try:
            with open(self.planfile, "rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest() != self.digest
        except OSError:
            return True

    def __enter__(self) -> "_PlanBytes":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self.fd is not None:
            os.close(self.fd)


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

    Weirkey's token and run key stay out of it, since providers, modules and `external`
    programs can read it.

    `default` is left unset: Atlantis doesn't select it either, and a `cloud` block naming its
    own workspace rejects TF_WORKSPACE=default.
    """
    env = {k: v for k, v in os.environ.items() if k not in SECRETS}
    workspace = _atlantis_workspace()
    if workspace not in (None, "", "default") and "TF_WORKSPACE" not in env:
        env["TF_WORKSPACE"] = workspace
    return env


def _terraform(
    *args: str, capture: bool = False, pass_fds: tuple[int, ...] = ()
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603
            args, check=False, text=True, capture_output=capture, env=_env(), pass_fds=pass_fds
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
    rid, action, key = claimed["id"], claimed["action"], claimed["run_key"]
    args = [terraform, "plan", "-input=false", f"-out={planfile}"]
    args += ["-destroy"] if action == "terraform.destroy" else []
    args += [f"-target={t}" for t in claimed["targets"]]
    workspace = _atlantis_workspace()
    if workspace and os.path.isfile(f"env/{workspace}.tfvars"):
        # Atlantis's own plan step uses this file too.
        args += ["-var-file", f"env/{workspace}.tfvars"]
    if _terraform(*args).returncode != 0:
        failed = {"run_key": key, "commit": commit, "ok": False, "detail": "terraform plan failed"}
        _call(http, f"/v1/terraform/runs/{rid}/result", failed)
        _fail("terraform plan failed")
    try:
        plan = _PlanBytes(planfile)
    except OSError as exc:
        error = f"could not read and seal the plan file: {exc}"
        failed = {"run_key": key, "commit": commit, "ok": False, "detail": error}
        _call(http, f"/v1/terraform/runs/{rid}/result", failed)
        _fail(error)
    with plan:
        shown = _terraform(terraform, "show", "-json", plan.path, capture=True, pass_fds=plan.fds)
        detail = None
        if shown.returncode != 0:
            detail = "terraform show failed"
        elif plan.changed():
            detail = "the plan file changed while terraform show read it"
    if detail:
        failed = {"run_key": key, "commit": commit, "ok": False, "detail": detail}
        _call(http, f"/v1/terraform/runs/{rid}/result", failed)
        _fail(f"{detail}: {shown.stderr.strip()}" if shown.returncode else detail)
    report = {
        "run_key": key,
        "commit": commit,
        "url": url,
        "resource_changes": _resource_changes(json.loads(shown.stdout)),
        "plan_digest": plan.digest,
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


def _apply(
    http: httpx.Client, rid: str, ticket: str, planfile: str, commit: str | None, terraform: str
) -> None:
    """Trade the one-time apply ticket, with the plan file's digest, for the apply."""
    try:
        plan = _PlanBytes(planfile)
    except OSError as exc:
        _fail(f"could not read and seal the plan file: {exc}")
    with plan:
        body = {"apply_ticket": ticket, "plan_digest": plan.digest, "commit": commit}
        started = _call(http, f"/v1/terraform/runs/{rid}/apply", body)
        args = (terraform, "apply", "-input=false", plan.path)
        code = _terraform(*args, pass_fds=plan.fds).returncode
        changed = plan.changed()
    result = {
        "commit": commit,
        "ok": code == 0 and not changed,
        "apply_token": started["apply_token"],
    }
    if code != 0:
        result["detail"] = f"terraform apply exited {code}"
    elif changed:
        result["detail"] = "the plan file changed while terraform apply read it"
    _call(http, f"/v1/terraform/runs/{rid}/result", result)
    if code != 0:
        raise typer.Exit(code)
    if changed:
        _fail(result["detail"])


@app.command()
def plan(
    planfile: PlanfileOpt,
    run: RunOpt = None,
    run_key: RunKeyOpt = None,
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
        claimed = _claim(http, run, run_key, project, branch, directory, commit, planfile)
        verdict = _plan(http, claimed, planfile, commit, terraform, url)
        if verdict["apply"]:
            _save_ticket(planfile, claimed["id"], verdict["apply_ticket"])


@app.command()
def apply(
    planfile: PlanfileOpt,
    run: RunOpt = None,
    run_key: RunKeyOpt = None,
    directory: WorkspaceOpt = None,
    project: ProjectOpt = None,
    branch: BranchOpt = None,
    commit: CommitOpt = None,
    terraform: TerraformOpt = None,
) -> None:
    """Apply the checked plan, only if Weirkey still allows it, and report the outcome."""
    terraform = _binary(terraform)
    # The ticket is all this phase needs: it names the run and works once.
    ticket = _saved_ticket(planfile, run)
    if not ticket:
        _fail("no apply ticket beside the plan file: Weirkey accepted no plan here to apply")
    _forget_ticket(planfile)
    with make_http() as http:
        _apply(http, *ticket, planfile, commit, terraform)


@app.command("run")
def run_(
    run: RunOpt = None,
    run_key: RunKeyOpt = None,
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
        claimed = _claim(http, run, run_key, None, branch, directory)
        verdict = _plan(http, claimed, planfile, commit, terraform, url)
        if verdict["apply"]:
            _apply(http, claimed["id"], verdict["apply_ticket"], planfile, commit, terraform)
