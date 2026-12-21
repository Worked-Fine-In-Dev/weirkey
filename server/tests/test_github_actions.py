import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tests.conftest import auth
from tests.test_atlantis import (
    FAKE_TERRAFORM,
    RUNNER_TOKEN,
    _Step,
    events,
    replay_the_dispatched_key,
)
from tests.test_atlantis import settings as settings  # noqa: F401
from weirkey import terraform_step
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import WORKSPACE, TerraformExecutor, pipeline
from weirkey_server.terraform.github_actions import GitHubActions
from weirkey_server.terraform.pipeline import Runs

API = "https://api.github.com"
CONFIG = {"runner": "github-actions", "repository": "acme/infra", "workspace": "payments"}
RUN_URL = "https://github.com/acme/infra/actions/runs/42"


class FakeGitHub:
    """GitHub Actions running a workflow whose job runs `weirkey terraform run` via the CLI."""

    def __init__(self, app: Any, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.app, self.calls = app, []  # type: ignore[var-annotated]
        self.branch = "main"
        self.idle = False
        self.details = True
        self.status = 200
        self.command = "run"
        self.before_step: Any = None
        tf = tmp / "terraform"
        tf.write_text(FAKE_TERRAFORM.format(python=sys.executable))
        tf.chmod(0o755)
        self.log = tmp / "tf.log"
        self.env = {
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "GITHUB_SHA": "abc123",
            "WEIRKEY_WORKSPACE": "payments",
            "WEIRKEY_PIPELINE_URL": RUN_URL,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def step(self, run_id: str, *args: str, run_key: str = "") -> int:
        env = {**self.env, "WEIRKEY_RUN_ID": run_id, "WEIRKEY_RUN_KEY": run_key}
        env["GITHUB_REF_NAME"] = self.branch
        result = CliRunner().invoke(terraform_step.app, [self.command, *args], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer gh-token"
        assert req.headers["x-github-api-version"] == "2022-11-28"
        if req.url.path == "/repos/acme/infra/actions/runs/42/cancel":
            self.calls.append("cancel")
            return httpx.Response(202)
        assert req.url.path == "/repos/acme/infra/actions/workflows/weirkey.yml/dispatches"
        body = json.loads(req.content)
        assert body["ref"] == "main" and body["inputs"]["workspace"] == "payments"
        assert body["return_run_details"] is True
        self.calls.append("dispatch")
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "Unexpected inputs"})
        if self.before_step:
            self.before_step(body["inputs"]["weirkey_run"], body["inputs"]["weirkey_run_key"])
        if not self.idle:
            self.step(body["inputs"]["weirkey_run"], run_key=body["inputs"]["weirkey_run_key"])
        if not self.details:
            return httpx.Response(204)
        return httpx.Response(
            200, json={"workflow_run_id": 42, "run_url": f"{API}/x", "html_url": RUN_URL}
        )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """A sleep that moves Weirkey's clock on, so windows end without waiting for them."""
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    sleep.reset = lambda: offset.__setitem__(0, timedelta())  # type: ignore[attr-defined]
    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeGitHub:  # type: ignore[no-untyped-def]
    f = FakeGitHub(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    github = GitHubActions("gh-token", API, runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"github-actions": github})}
    return f


@pytest.fixture
def ask(client: TestClient, make_actor):  # type: ignore[no-untyped-def]
    client.post(
        "/v1/systems",
        json={"name": "infra", "kind": "terraform", "environment": "staging", "config": CONFIG},
    )
    system = next(s for s in client.get("/v1/systems").json() if s["name"] == "infra")
    dev, lead = make_actor("dev"), make_actor("lead")

    def _ask(action: str = "terraform.apply") -> str:
        scope = {"action": action, "resources": ["aws_instance.web"], "duration_seconds": 900}
        rid: str = client.post(
            "/v1/requests",
            json={"system_id": system["id"], "scope": scope},
            headers=auth(dev["token"]),
        ).json()["id"]
        r = client.post(
            f"/v1/requests/{rid}/approvals",
            json={"verdict": "approve"},
            headers=auth(lead["token"]),
        )
        assert r.json()["status"] == "approved", r.text
        return rid

    def _execute(rid: str) -> httpx.Response:
        return client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))

    _ask.execute = _execute  # type: ignore[attr-defined]
    return _ask


def test_apply_runs_only_the_checked_targeted_plan(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    rid = ask()
    r = ask.execute(rid)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert fake.calls == ["dispatch"]
    assert fake.terraform_calls() == ["plan", "show", "apply"]
    first_plan = json.loads(fake.log.read_text().splitlines()[0])
    assert "-target=aws_instance.web" in first_plan and "-destroy" not in first_plan
    result = r.json()["execution"]["result"]
    assert result["applied"] is True and result["url"] == RUN_URL
    assert result["changes"] == [{"address": "aws_instance.web", "actions": ["update"]}]
    log = events(client, rid)
    planned = next(e for e in log if e["event_type"] == "terraform.run_planned")
    assert planned["payload"]["url"] == RUN_URL and planned["payload"]["commit"] == "abc123"
    assert {"terraform.run_applying", "terraform.run_applied"} <= {e["event_type"] for e in log}
    assert "hunter2" not in json.dumps(log)
    assert ask.execute(ask()).json()["status"] == "completed"


def test_plan_only_never_applies(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    r = ask.execute(ask("terraform.plan"))
    assert r.json()["status"] == "completed", r.text
    assert "apply" not in fake.terraform_calls() and "cancel" not in fake.calls
    assert "it will not be applied" in fake.outputs[0]


def test_destroy_plans_with_destroy(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    assert ask.execute(ask("terraform.destroy")).json()["status"] == "completed"
    assert "-destroy" in json.loads(fake.log.read_text().splitlines()[0])


def test_a_wrong_plan_is_refused_and_never_applied(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_EXTRA"] = json.dumps(
        [{"address": "aws_iam_role.r", "change": {"actions": ["update"]}}]
    )
    rid = ask()
    r = ask.execute(rid)
    assert r.status_code == 502 and "outside the approval: aws_iam_role.r" in r.json()["detail"]
    assert "apply" not in fake.terraform_calls()
    assert "terraform.run_refused" in [e["event_type"] for e in events(client, rid)]


def test_failed_plan_and_apply_fail_the_request(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_PLAN_CODE"] = "1"
    r = ask.execute(ask())
    assert r.status_code == 502 and "terraform plan failed" in r.json()["detail"]
    fake.env["FAKE_PLAN_CODE"], fake.env["FAKE_APPLY_CODE"] = "0", "1"
    r = ask.execute(ask())
    assert r.status_code == 502 and "terraform apply exited 1" in r.json()["detail"]


def test_a_pipeline_that_never_plans_is_cancelled(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.idle = True
    r = ask.execute(ask())
    assert r.status_code == 502 and "window ended" in r.json()["detail"]
    assert fake.calls == ["dispatch", "cancel"]


def test_another_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.branch = "feature"
    r = ask.execute(ask())
    assert r.status_code == 502 and "window ended" in r.json()["detail"]
    assert "no open Weirkey run" in fake.outputs[0] and fake.terraform_calls() == []
    assert fake.calls == ["dispatch", "cancel"]


def test_a_late_job_cannot_use_a_closed_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    started: list[str] = []
    fake.idle = True
    fake.before_step = lambda run_id, run_key: started.extend([run_id, run_key])
    assert ask.execute(ask()).status_code == 502
    assert fake.step(started[0], run_key=started[1]) == 1
    assert "no open Weirkey run" in fake.outputs[-1]
    assert fake.terraform_calls() == []


def test_apply_still_running_keeps_the_project_locked(client, fake, ask, clock) -> None:  # type: ignore[no-untyped-def]
    def plan_then_start_apply(run_id: str, run_key: str) -> None:
        fake.command = "plan"
        assert fake.step(run_id, run_key=run_key) == 0, fake.outputs[-1]
        # The plan step left the apply ticket its accepted plan gave, nothing else, for the apply.
        saved = terraform_step._saved_ticket(fake.env["PLANFILE"], run_id)
        assert saved and saved[1] != run_key
        planfile = Path(fake.env["PLANFILE"]).read_bytes()
        step = _Step(fake.app, headers=auth(RUNNER_TOKEN))
        digest = hashlib.sha256(planfile).hexdigest()
        body = {"commit": "abc123", "apply_ticket": saved[1], "plan_digest": digest}
        r = step.post(f"/v1/terraform/runs/{run_id}/apply", json=body)
        assert r.status_code == 200, r.text

    fake.idle, fake.before_step = True, plan_then_start_apply
    r = ask.execute(ask())
    assert r.json()["status"] == "completed", r.text
    result = r.json()["execution"]["result"]
    assert result["status"] == "applying" and result["applied"] is False
    assert "cancel" not in fake.calls
    clock.reset()  # a later request, while the apply still runs
    r = ask.execute(ask())
    assert r.status_code == 502 and "another Weirkey request is running" in r.json()["detail"]


def test_dispatch_without_run_details_still_works(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.details = False
    r = ask.execute(ask())
    assert r.json()["status"] == "completed", r.text
    assert "url" not in r.json()["execution"]["result"]
    fake.idle = True
    assert ask.execute(ask()).status_code == 502
    assert "cancel" not in fake.calls


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, "GitHub refused the token (401)"),
        (404, "GitHub has no workflow weirkey.yml in acme/infra"),
        (422, "needs the weirkey_run, weirkey_run_key and workspace inputs"),
    ],
)
def test_dispatch_errors_free_the_project(client, fake, ask, status, error) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and error in r.json()["detail"]
    fake.status = 200
    assert ask.execute(ask()).json()["status"] == "completed"


def test_the_repository_root_is_a_workspace() -> None:
    assert WORKSPACE.match(".") and WORKSPACE.match("live/payments")
    assert not any(WORKSPACE.match(w) for w in ["..", "./..", "a/../b", "/etc", ".x"])


def test_run_needs_a_run_id() -> None:
    result = CliRunner().invoke(terraform_step.app, ["run"], env={"WEIRKEY_RUN_ID": ""})
    assert result.exit_code == 1 and "WEIRKEY_RUN_ID" in result.output


def test_setup_errors() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"github-actions": GitHubActions(None, API, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_GITHUB_ACTIONS_TOKEN"):
        ex.run(g, ex.plan(g))
    for bad, field in [
        ({"workspace": "../secrets"}, "invalid workspace"),
        ({"workflow": "../x.yml"}, "config.workflow"),
        ({"repository": "x"}, "config.repository"),
    ]:
        with pytest.raises(InvalidInputError, match=field):
            ex.plan(Grant("r", "infra", {**CONFIG, **bad}, scope, g.expires_at))


ROOT = Path(__file__).parents[2]


def test_the_action_and_example_workflow() -> None:
    action = yaml.safe_load((ROOT / "actions/terraform/action.yml").read_text())
    step = action["runs"]["steps"][-1]
    assert "weirkey terraform run" in step["run"] and "${{" not in step["run"]
    assert step["env"]["WEIRKEY_RUN_ID"] == "${{ inputs.run }}"
    assert step["env"]["WEIRKEY_RUN_KEY"] == "${{ inputs.run-key }}"
    # It holds the runner token: install only locked, hashed wheels and build nothing.
    assert "uvx" not in step["run"] and "pip install" not in step["run"]
    sync = step["run"][step["run"].index("uv sync") : step["run"].index("exec 3<")]
    # --reinstall: a reused runner's environment is never trusted, only the lock's hashes.
    flags = ["--frozen", "--no-build", "--reinstall", "--no-install-project", "--package weirkey"]
    for flag in flags:
        assert flag in sync, flag
    # The token goes to the step on a pipe, and the step replaces the shell that had it.
    tail = step["run"][step["run"].index("exec 3<") :]
    assert "unset WEIRKEY_RUNNER_TOKEN\n" in tail and "WEIRKEY_RUNNER_TOKEN_FD=3 " in tail
    assert tail.rstrip().endswith('exec "$python" -P -m weirkey terraform run')
    assert (ROOT / "sdk-python/pyproject.toml").exists()
    flow = yaml.safe_load((ROOT / "examples/github-actions/weirkey.yml").read_text())
    inputs = flow[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"weirkey_run", "weirkey_run_key", "workspace"}
    assert flow["jobs"]["terraform"]["steps"][-1]["with"]["run-key"] == (
        "${{ inputs.weirkey_run_key }}"
    )
    assert flow["concurrency"]["cancel-in-progress"] is False
    job = flow["jobs"]["terraform"]
    assert job["environment"] == "weirkey"
    for s in job["steps"]:
        assert "${{" not in s.get("run", ""), "inputs go through env or with, never into scripts"
        if "uses" in s and not s["uses"].startswith("Worked-Fine-In-Dev/"):
            assert re.search(r"@[0-9a-f]{40}$", s["uses"]), s["uses"]
    # It gets the runner token, so the example names no branch or tag that could move.
    assert (
        job["steps"][-1]["uses"]
        == "Worked-Fine-In-Dev/weirkey/actions/terraform@RELEASE_COMMIT_SHA"
    )


def test_the_gate_action_installs_only_locked_wheels() -> None:
    action = yaml.safe_load((ROOT / "actions/gate/action.yml").read_text())
    step = next(s for s in action["runs"]["steps"] if s.get("id") == "gate")
    assert step["env"]["WEIRKEY_TOKEN"] == "${{ inputs.token }}"
    script = (ROOT / "actions/gate/gate.sh").read_text()
    # It holds the Weirkey token: install only locked, hashed wheels and build nothing.
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert "uvx" not in code and "pip install" not in code and "--from" not in code
    sync = code[code.index("uv sync") : code.index("uv run")]
    flags = ["--frozen", "--no-build", "--reinstall", "--no-install-project", "--package weirkey"]
    for flag in flags:
        assert flag in sync, flag
    run = code[code.index("uv run") :]
    assert "--no-sync" in run and "--frozen" in run and "python -P -m weirkey" in run


def test_a_replayed_dispatch_key_fails_the_run(client, fake, ask, app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # The key the build was started with only claims the run once: replayed, it fails the run.
    replayed = replay_the_dispatched_key(monkeypatch, app)
    r = ask.execute(ask())
    assert replayed == [404, 404]
    assert r.status_code == 502 and "second step" in r.json()["detail"]
    assert "apply" not in fake.terraform_calls()


def test_separate_plan_and_apply_steps_keep_the_run_key_from_terraform(  # type: ignore[no-untyped-def]
    client, fake, ask, monkeypatch
) -> None:
    key_file = Path(fake.env["PLANFILE"] + ".weirkey-ticket")
    real = subprocess.run
    seen: list[tuple[str, bool]] = []

    def run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((Path(args[0]).name + " " + args[1], key_file.exists()))
        return real(args, **kwargs)  # noqa: S603

    def plan_then_apply(run_id: str, run_key: str) -> None:
        fake.command = "plan"
        assert fake.step(run_id, run_key=run_key) == 0, fake.outputs[-1]
        assert key_file.exists()  # left for the apply step, once Terraform exited
        fake.command = "apply"
        assert fake.step(run_id, run_key=run_key) == 0, fake.outputs[-1]

    monkeypatch.setattr(terraform_step.subprocess, "run", run)
    fake.idle, fake.before_step = True, plan_then_apply
    r = ask.execute(ask())
    assert r.json()["status"] == "completed", r.text
    assert [c for c, _ in seen] == ["terraform plan", "terraform show", "terraform apply"]
    assert not any(exists for _, exists in seen), seen
    assert not key_file.exists()


# The newest uv each setup-uv commit bundles a checksum for (its known-checksums.json).
SETUP_UV_NEWEST_CHECKSUMMED = {"36300bab3f61b84e19f32b6bd26b7897f3c7e951": "0.13.12"}


def _semver(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


@pytest.mark.parametrize("path", ["actions/gate/action.yml", "actions/terraform/action.yml"])
def test_actions_pin_a_checksummed_uv(path: str) -> None:
    # Their uv runs next to a Weirkey token: never the caller's or the newest uv, only a fixed
    # one whose checksum ships with the pinned setup-uv, kept at the image's uv.
    action = yaml.safe_load((ROOT / path).read_text())
    setup = next(s for s in action["runs"]["steps"] if "astral-sh/setup-uv@" in s.get("uses", ""))
    sha = setup["uses"].split("@", 1)[1]
    with_ = setup["with"]
    assert with_.get("require-checksums") == "true"
    assert "version-file" not in with_ and "checksum" not in with_
    version = with_.get("version")
    assert isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version), version
    dockerfile = (ROOT / "server/Dockerfile").read_text()
    image_uv = re.search(r"^FROM ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)@", dockerfile, re.M)
    assert image_uv, "server/Dockerfile names no uv tag"
    # A new setup-uv commit needs its newest checksummed uv recorded above.
    assert sha in SETUP_UV_NEWEST_CHECKSUMMED, f"record the newest uv setup-uv {sha} bundles"
    newest = SETUP_UV_NEWEST_CHECKSUMMED[sha]
    expected = min(image_uv[1], newest, key=_semver)
    assert version == expected, f"pin uv {expected}: the image's uv, or the newest checksummed"


def test_an_apply_step_applies_only_the_plan_weirkey_checked(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    def plan_change_apply(run_id: str, run_key: str) -> None:
        fake.command = "plan"
        assert fake.step(run_id, run_key=run_key) == 0, fake.outputs[-1]
        # Something swaps the plan file between the plan and apply steps.
        Path(fake.env["PLANFILE"]).write_text('{"resource_changes": []}')
        fake.command = "apply"
        assert fake.step(run_id, run_key=run_key) == 1
        assert "isn't the plan Weirkey checked" in fake.outputs[-1]

    fake.idle, fake.before_step = True, plan_change_apply
    r = ask.execute(ask())
    assert r.status_code == 502 and "isn't the plan Weirkey checked" in r.json()["detail"], r.text
    assert fake.terraform_calls() == ["plan", "show"]
