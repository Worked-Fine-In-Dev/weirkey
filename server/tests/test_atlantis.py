import hashlib
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import typer
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tests.conftest import ADMIN_TOKEN, auth
from weirkey import terraform_step
from weirkey_server.config import Settings
from weirkey_server.execution import Grant
from weirkey_server.models import AccessRequest, RequestStatus, TerraformRun, utcnow
from weirkey_server.terraform import TerraformExecutor, pipeline
from weirkey_server.terraform.atlantis import Atlantis
from weirkey_server.terraform.pipeline import Runs

RUNNER_TOKEN = "wk_runner_token_0123456789abcdef0123"
ATLANTIS_RUNNER_TOKEN = "wk_atlantis_runner_token_0123456789abcdef"
RUN_KEY = "k" * 43
DIGEST = "d" * 64
ATLANTIS = "https://atlantis.example.com"
CONFIG = {"runner": "atlantis", "repository": "acme/infra", "workspace": "payments", "ref": "main"}
FAKE_TERRAFORM = """#!{python}
import contextlib, json, os, sys
args = sys.argv[1:]
def swap():
    # Code Terraform runs, such as a provider, replacing the plan with one Weirkey never saw.
    rcs = [{{"address": "aws_instance.db", "change": {{"actions": ["delete"]}}}}]
    for path in {{os.environ["PLANFILE"], args[-1]}}:
        with contextlib.suppress(OSError), open(path, "w") as f:
            json.dump({{"resource_changes": rcs}}, f)
with open(os.environ["FAKE_TF_LOG"], "a") as log:
    log.write(json.dumps(args + ["ws=" + os.environ.get("TF_WORKSPACE", "")]) + "\\n")
if args[0] == "plan":
    out = next(a.split("=", 1)[1] for a in args if a.startswith("-out="))
    targets = [a.split("=", 1)[1] for a in args if a.startswith("-target=")]
    action = "delete" if "-destroy" in args else os.environ.get("FAKE_ACTION", "update")
    rcs = [
        {{"address": t, "change": {{"actions": [action], "after": {{"password": "hunter2"}}}}}}
        for t in targets
    ] + json.loads(os.environ.get("FAKE_EXTRA", "[]"))
    with open(out, "w") as f:
        json.dump({{"resource_changes": rcs}}, f)
    sys.exit(int(os.environ.get("FAKE_PLAN_CODE", "0")))
if args[0] == "show":
    print(open(args[-1]).read())
    if os.environ.get("FAKE_SWAP") == "show":
        swap()
if args[0] == "apply":
    if os.environ.get("FAKE_SWAP") == "apply":
        swap()
    with open(args[-1]) as f, open(os.environ["FAKE_TF_LOG"] + ".applied", "a") as log:
        addresses = [rc["address"] for rc in json.load(f)["resource_changes"]]
        log.write(json.dumps(addresses) + "\\n")
    sys.exit(int(os.environ.get("FAKE_APPLY_CODE", "0")))
"""


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    url = os.environ.get("WEIRKEY_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'test.db'}"
    return Settings(
        database_url=url,
        bootstrap_admin_token=ADMIN_TOKEN,
        sweep_interval_seconds=0,
        runner_token=RUNNER_TOKEN,
        atlantis_runner_token=ATLANTIS_RUNNER_TOKEN,
        allow_unkeyed_evidence=True,
    )


class _Step(TestClient):
    """A client for the step that leaves the app's lifespan alone."""

    def __enter__(self) -> "_Step":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class FakeAtlantis:
    """Atlantis running the weirkey workflow: plan steps, then apply steps, via the real CLI."""

    def __init__(self, app: Any, tmp: Path, monkeypatch: pytest.MonkeyPatch, **env: str) -> None:
        self.app, self.tmp, self.calls = app, tmp, []  # type: ignore[var-annotated]
        self.workflow = "weirkey"
        self.branch = "main"
        self.slow: set[str] = set()
        self.before_step: Any = None
        tf = tmp / "terraform"
        tf.write_text(FAKE_TERRAFORM.format(python=sys.executable))
        tf.chmod(0o755)
        self.log = tmp / "tf.log"
        self.env = {
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "BASE_REPO_OWNER": "acme",
            "BASE_REPO_NAME": "infra",
            "PROJECT_NAME": "payments",
            "HEAD_COMMIT": "abc123",
            "PULL_NUM": "-4821",  # an API run, as newer Atlantis numbers it
            **env,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(ATLANTIS_RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def ticket(self) -> tuple[str, str]:
        """The run and apply ticket the plan step left beside the plan file."""
        rid, ticket = Path(self.env["PLANFILE"] + ".weirkey-ticket").read_text().split()
        return rid, ticket

    def digest(self) -> str:
        return hashlib.sha256(Path(self.env["PLANFILE"]).read_bytes()).hexdigest()

    def step(self, command: str) -> int:
        env = {**self.env, "HEAD_BRANCH_NAME": self.branch}
        result = CliRunner().invoke(terraform_step.app, [command], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["x-atlantis-token"] == "atlantis-secret"
        command = req.url.path.removeprefix("/api/")
        body = json.loads(req.content)
        assert body == {
            "Repository": "acme/infra",
            "Ref": "main",
            "Type": "Github",
            "Projects": ["payments"],
        }
        self.calls.append(command)
        if self.before_step:
            self.before_step(command)
        if command in self.slow:
            raise httpx.ReadTimeout("slow", request=req)
        if self.workflow != "weirkey":
            return httpx.Response(200, json={"ProjectResults": [{"Error": None}]})
        code = self.step("plan")
        if command == "apply" and code == 0:
            code = self.step("apply")
        failure = None if code == 0 else "step failed"
        return httpx.Response(200, json={"ProjectResults": [{"Failure": failure}]})


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeAtlantis:  # type: ignore[no-untyped-def]
    f = FakeAtlantis(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory)
    atlantis = Atlantis(ATLANTIS, "atlantis-secret", runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"atlantis": atlantis})}
    return f


@pytest.fixture
def ask(client: TestClient, make_actor):  # type: ignore[no-untyped-def]
    client.post(
        "/v1/systems",
        json={"name": "infra", "kind": "terraform", "environment": "staging", "config": CONFIG},
    )
    system = next(s for s in client.get("/v1/systems").json() if s["name"] == "infra")
    dev, lead = make_actor("dev"), make_actor("lead")

    def _ask(action: str = "terraform.apply", resources: list[str] | None = None) -> str:
        scope = {
            "action": action,
            "resources": resources or ["aws_instance.web"],
            "duration_seconds": 900,
        }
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


def events(client: TestClient, rid: str) -> list[dict[str, Any]]:
    return client.get("/v1/evidence", params={"request_id": rid}).json()  # type: ignore[no-any-return]


def test_apply_runs_only_the_checked_targeted_plan(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    rid = ask()
    r = ask.execute(rid)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert fake.calls == ["plan", "apply"]
    assert fake.terraform_calls() == ["plan", "show", "plan", "show", "apply"]
    first_plan = json.loads(fake.log.read_text().splitlines()[0])
    assert "-target=aws_instance.web" in first_plan and "-destroy" not in first_plan
    kinds = [e["event_type"] for e in events(client, rid)]
    assert kinds.count("terraform.run_planned") == 2
    assert {"terraform.run_applying", "terraform.run_applied", "action.executed"} <= set(kinds)
    executed = next(e for e in events(client, rid) if e["event_type"] == "action.executed")
    out = executed["payload"]
    assert out["applied"] is True and out["project"] == "payments"
    assert out["changes"] == [{"address": "aws_instance.web", "actions": ["update"]}]
    assert "hunter2" not in json.dumps(events(client, rid))
    # The project is free again for the next request.
    assert ask.execute(ask()).json()["status"] == "completed"


def test_plan_only_never_asks_atlantis_to_apply(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    rid = ask("terraform.plan")
    r = ask.execute(rid)
    assert r.json()["status"] == "completed", r.text
    assert fake.calls == ["plan"] and "apply" not in fake.terraform_calls()
    assert "it will not be applied" in fake.outputs[0]
    # A late apply step finds nothing to apply.
    assert fake.step("apply") == 1


def test_destroy_plans_with_destroy(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    r = ask.execute(ask("terraform.destroy"))
    assert r.json()["status"] == "completed", r.text
    assert "-destroy" in json.loads(fake.log.read_text().splitlines()[0])


@pytest.mark.parametrize(
    ("env", "error"),
    [
        (
            {
                "FAKE_EXTRA": json.dumps(
                    [{"address": "aws_iam_role.r", "change": {"actions": ["update"]}}]
                )
            },
            "outside the approval: aws_iam_role.r",
        ),
        ({"FAKE_ACTION": "delete"}, "may not make these changes"),
    ],
)
def test_a_wrong_plan_is_refused_and_never_applied(client, fake, ask, env, error) -> None:  # type: ignore[no-untyped-def]
    fake.env.update(env)
    rid = ask()
    r = ask.execute(rid)
    assert r.status_code == 502 and error in r.json()["detail"]
    assert fake.calls == ["plan"] and "apply" not in fake.terraform_calls()
    assert "terraform.run_refused" in [e["event_type"] for e in events(client, rid)]


@pytest.fixture(params=["sealed", "unsealed"])
def sealing(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Terraform reads a sealed copy of the plan on Linux; elsewhere the step checks the file."""
    if request.param == "unsealed":
        monkeypatch.setattr(terraform_step, "_seal", lambda _: None)
    elif sys.platform != "linux":
        pytest.skip("sealed plans need Linux")
    return str(request.param)


def test_a_plan_swapped_after_terraform_show_is_never_applied(client, fake, ask, sealing) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_SWAP"] = "show"
    r = ask.execute(ask())
    error = {
        "sealed": "isn't the plan Weirkey checked",
        "unsealed": "the plan file changed while terraform show read it",
    }[sealing]
    assert r.status_code == 502 and error in r.json()["detail"], r.text
    assert "apply" not in fake.terraform_calls()


def test_apply_applies_only_the_plan_it_hashed(client, fake, ask, sealing) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_SWAP"] = "apply"
    r = ask.execute(ask())
    applied = Path(f"{fake.log}.applied").read_text().splitlines()
    if sealing == "sealed":
        assert r.json()["status"] == "completed", r.text
        assert [json.loads(a) for a in applied] == [["aws_instance.web"]]
    else:
        assert r.status_code == 502
        assert "the plan file changed while terraform apply read it" in r.json()["detail"]


def test_a_plan_that_cannot_be_sealed_is_never_applied(client, fake, ask, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    if sys.platform != "linux":
        pytest.skip("sealed plans need Linux")

    def no_memfd(*_: object) -> int:
        raise OSError(38, "Function not implemented")

    monkeypatch.setattr(terraform_step.os, "memfd_create", no_memfd)
    r = ask.execute(ask())
    assert r.status_code == 502 and "could not read and seal the plan" in r.json()["detail"], r.text
    assert fake.terraform_calls() == ["plan"]


def test_terraform_cannot_change_a_sealed_plan(tmp_path: Path) -> None:
    if sys.platform != "linux":
        pytest.skip("sealed plans need Linux")
    planfile = tmp_path / "plan.tfplan"
    planfile.write_bytes(b"checked")
    with terraform_step._PlanBytes(str(planfile)) as sealed:
        assert sealed.digest == hashlib.sha256(b"checked").hexdigest()
        planfile.write_bytes(b"swapped")
        with pytest.raises(OSError):
            fd = os.open(sealed.path, os.O_WRONLY)
            os.write(fd, b"swapped")
        reader = [sys.executable, "-c", f"print(open({sealed.path!r}).read())"]
        out = subprocess.run(reader, pass_fds=sealed.fds, capture_output=True, text=True)  # noqa: S603
        assert out.stdout.strip() == "checked" and not sealed.changed()


def test_a_project_on_another_workflow_never_applies(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.workflow = "default"
    r = ask.execute(ask())
    assert r.status_code == 502 and "without Weirkey's step" in r.json()["detail"]
    assert fake.calls == ["plan"]


def test_failed_terraform_plan_and_apply_fail_the_request(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_PLAN_CODE"] = "1"
    r = ask.execute(ask())
    assert r.status_code == 502 and "terraform plan failed" in r.json()["detail"]
    fake.env["FAKE_PLAN_CODE"], fake.env["FAKE_APPLY_CODE"] = "0", "1"
    r = ask.execute(ask())
    assert r.status_code == 502 and "terraform apply exited 1" in r.json()["detail"]


def test_plan_outlasting_the_window_closes_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.slow.add("plan")
    r = ask.execute(ask())
    assert r.status_code == 502 and "window ended" in r.json()["detail"]
    # Atlantis's late plan step can't claim the run any more.
    assert fake.step("plan") == 1 and "no open Weirkey run" in fake.outputs[-1]


def test_apply_still_running_keeps_the_project_locked(client, fake, ask, app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    applying: list[str] = []

    def start_apply(command: str) -> None:
        if command == "apply":
            fake.step("plan")
            step = _Step(fake.app, headers=auth(ATLANTIS_RUNNER_TOKEN))
            run_id, ticket = fake.ticket()
            body = {"commit": "abc123", "apply_ticket": ticket, "plan_digest": fake.digest()}
            r = step.post(f"/v1/terraform/runs/{run_id}/apply", json=body)
            assert r.status_code == 200, r.text
            applying.extend([run_id, r.json()["apply_token"]])
            fake.slow.add("apply")

    fake.before_step = start_apply
    rid = ask()
    r = ask.execute(rid)
    assert r.json()["status"] == "completed", r.text
    result = r.json()["execution"]["result"]
    assert result["status"] == "applying" and result["applied"] is False
    r = ask.execute(ask())
    assert r.status_code == 502 and "another Weirkey request is running" in r.json()["detail"]

    # Past the window plus grace the lock lapses, yet the apply can still report its outcome.
    later = utcnow() + timedelta(hours=1)
    monkeypatch.setattr(pipeline, "utcnow", lambda: later)
    scope = {"action": "terraform.apply", "resources": ["aws_instance.web"]}
    g = Grant(ask(), "infra", CONFIG, scope, later + timedelta(minutes=15))
    plan = {"action": "terraform.apply", "targets": ["aws_instance.web"], "workspace": "payments"}
    key = "atlantis:acme/infra:payments"
    Runs(app.state.session_factory).open(g, plan, "atlantis", key, "main")
    step = _Step(fake.app, headers=auth(ATLANTIS_RUNNER_TOKEN))
    result_url, token = f"/v1/terraform/runs/{applying[0]}/result", applying[1]
    body = {"commit": "abc123", "ok": True, "apply_token": token}
    r = step.post(result_url, json=body)
    assert r.status_code == 200 and r.json()["state"] == "applied", r.text
    assert "terraform.run_applied" in [e["event_type"] for e in events(client, rid)]


def test_a_request_cancelled_while_planning_never_applies(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    rid = ask()

    def cancel(command: str) -> None:
        if command == "apply":
            assert client.post(f"/v1/requests/{rid}/cancel").status_code == 200

    fake.before_step = cancel
    ask.execute(rid)
    assert "apply" not in fake.terraform_calls()
    assert "the request is cancelled" in fake.outputs[-1]
    assert client.get(f"/v1/requests/{rid}").json()["status"] == "cancelled"


def test_the_step_uses_the_project_workspace_and_its_variable_file(  # type: ignore[no-untyped-def]
    client, fake, ask, tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "env").mkdir()
    (tmp_path / "env" / "staging.tfvars").write_text("")
    fake.env["WORKSPACE"] = "staging"
    assert ask.execute(ask()).json()["status"] == "completed"
    calls = [json.loads(line) for line in fake.log.read_text().splitlines()]
    plan = next(c for c in calls if c[0] == "plan")
    assert plan[plan.index("-var-file") + 1] == "env/staging.tfvars"
    assert {c[-1] for c in calls} == {"ws=staging"}


def test_the_default_workspace_is_left_to_terraform(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["WORKSPACE"] = "default"
    assert ask.execute(ask()).json()["status"] == "completed"
    calls = [json.loads(line) for line in fake.log.read_text().splitlines()]
    assert {c[-1] for c in calls} == {"ws="}


def test_a_pull_request_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    def pr_plans_first(command: str) -> None:
        fake.branch = "feature"
        assert fake.step("plan") == 1 and "no open Weirkey run" in fake.outputs[-1]
        fake.branch = "main"

    fake.before_step = pr_plans_first
    assert ask.execute(ask()).json()["status"] == "completed"


def test_a_fork_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    def fork_plans_first(command: str) -> None:
        fake.env.update(HEAD_REPO_OWNER="mallory", HEAD_REPO_NAME="infra")
        assert fake.step("plan") == 1 and "another Atlantis server" in fake.outputs[-1]
        fake.env.update(HEAD_REPO_OWNER="acme", HEAD_REPO_NAME="infra")

    fake.before_step = fork_plans_first
    r = ask.execute(ask())
    assert r.status_code == 502 and "pull requests' code" in r.json()["detail"], r.text
    assert "plan" not in fake.terraform_calls()


@pytest.mark.parametrize("commit", ["abc123", "main"])
def test_a_pull_requests_plan_on_weirkeys_atlantis_fails_its_runs(  # type: ignore[no-untyped-def]
    client, fake, ask, caplog, commit
) -> None:
    # Weirkey's step running for a pull request shows that this Atlantis server, which holds
    # the runner token and plans and applies Weirkey's runs, also runs pull requests' code.
    def pr_plans_first(command: str) -> None:
        env = dict(fake.env)
        fake.env.update(PULL_NUM="7", HEAD_COMMIT=commit)
        assert fake.step("plan") == 1 and "403" in fake.outputs[-1]
        assert "plan pull requests on another Atlantis server or user" in fake.outputs[-1]
        fake.env = env

    fake.before_step = pr_plans_first
    rid = ask()
    r = ask.execute(rid)
    assert r.status_code == 502 and "pull requests' code" in r.json()["detail"], r.text
    assert "plan" not in fake.terraform_calls() and fake.calls == ["plan"]
    assert "pull requests' code" in caplog.text
    shared = [
        e for e in client.get("/v1/evidence").json() if e["event_type"].endswith("shared_runner")
    ]
    assert shared and shared[0]["payload"]["pull_num"] == "7"
    assert shared[0]["payload"]["failed_runs"]
    assert "terraform.run_failed" in [e["event_type"] for e in events(client, rid)]


@pytest.mark.parametrize(
    ("pull_num", "commit"),
    [(None, "main"), ("", "main"), ("0", "abc123"), ("x", "main")],
)
def test_a_pull_request_from_the_approved_branch_cannot_take_over_the_run(  # type: ignore[no-untyped-def]
    client, fake, ask, pull_num, commit
) -> None:
    def pr_plans_first(command: str) -> None:
        env = dict(fake.env)
        fake.env["HEAD_COMMIT"] = commit
        if pull_num is None:
            del fake.env["PULL_NUM"]
        else:
            fake.env["PULL_NUM"] = pull_num
        assert fake.step("plan") == 1 and "no open Weirkey run" in fake.outputs[-1]
        fake.env = env

    fake.before_step = pr_plans_first
    assert ask.execute(ask()).json()["status"] == "completed"
    assert fake.terraform_calls().count("plan") == 2


def test_an_api_run_of_older_atlantis_claims_with_pull_request_0(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    # Older Atlantis gives an API run pull request 0 and the requested ref as its commit.
    fake.env.update(PULL_NUM="0", HEAD_COMMIT="main")
    assert ask.execute(ask()).json()["status"] == "completed"
    assert "apply" in fake.terraform_calls()


def test_a_ci_run_cannot_be_claimed_by_project(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    scope = {"action": "terraform.apply", "resources": ["aws_instance.web"]}
    g = Grant(ask(), "infra", CONFIG, scope, utcnow() + timedelta(minutes=15))
    plan = {"action": "terraform.apply", "targets": ["aws_instance.web"], "workspace": "live/a"}
    key = "github-actions:acme/infra:live/a"
    Runs(app.state.session_factory).open(g, plan, "github-actions", key, "main")
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    body = {
        "runner": "github-actions",
        "repository": "acme/infra",
        "project": "live/a",
        "branch": "main",
        "pull_num": "-1",
    }
    assert step.post("/v1/terraform/runs/claim", json=body).status_code == 404


def test_only_the_step_that_started_an_apply_reports_its_outcome(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    scope = {"action": "terraform.apply", "resources": ["aws_instance.web"]}
    g = Grant(ask(), "infra", CONFIG, scope, utcnow() + timedelta(minutes=15))
    plan = {"action": "terraform.apply", "targets": ["aws_instance.web"], "workspace": "live/a"}
    with app.state.session_factory() as s:
        s.get(AccessRequest, g.request_id).status = RequestStatus.EXECUTING
        s.commit()
    rid = Runs(app.state.session_factory).open(
        g, plan, "ci", "ci:acme/infra:live/a", "main", RUN_KEY
    )
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    key = _claim_ci(step, rid, "live/a")
    ticket = _plan_ci(step, rid, key)
    started = step.post(
        f"/v1/terraform/runs/{rid}/apply",
        json={"commit": "abc123", "apply_ticket": ticket, "plan_digest": DIGEST},
    )
    token = started.json()["apply_token"]
    url = f"/v1/terraform/runs/{rid}/result"
    for ok, given in [(False, None), (False, "guess"), (True, None), (True, token + "x")]:
        body = {"run_key": key, "commit": "abc123", "ok": ok, "apply_token": given}
        r = step.post(url, json=body)
        assert r.status_code == 409 and "started this apply" in r.json()["detail"]
    assert Runs(app.state.session_factory).get(rid)["state"] == "applying"
    body = {"run_key": key, "commit": "abc123", "ok": False, "apply_token": token}
    body["detail"] = "exited 1"
    assert step.post(url, json=body).json()["state"] == "failed"


def test_the_step_keeps_weirkey_tokens_from_terraform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEIRKEY_RUNNER_TOKEN", "r" * 32)
    monkeypatch.setenv("WEIRKEY_TOKEN", "t" * 32)
    monkeypatch.setenv("WEIRKEY_RUN_KEY", RUN_KEY)
    monkeypatch.setenv("WEIRKEY_RUNNER_TOKEN_FILE", "/run/secrets/weirkey")
    monkeypatch.setenv("TF_VAR_region", "us-east-1")
    seen: dict[str, Any] = {}

    def run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(terraform_step.subprocess, "run", run)
    terraform_step._terraform("terraform", "plan")
    hidden = {
        "WEIRKEY_RUNNER_TOKEN",
        "WEIRKEY_TOKEN",
        "WEIRKEY_RUN_KEY",
        "WEIRKEY_RUNNER_TOKEN_FILE",
    }
    assert not hidden & set(seen)
    assert seen["TF_VAR_region"] == "us-east-1"


def test_terraform_never_finds_the_run_key_on_disk(  # type: ignore[no-untyped-def]
    client, fake, ask, monkeypatch
) -> None:
    key_file = Path(fake.env["PLANFILE"] + ".weirkey-ticket")
    real = subprocess.run
    seen: list[tuple[str, bool]] = []

    def run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((Path(args[0]).name + " " + args[1], key_file.exists()))
        return real(args, **kwargs)  # noqa: S603

    monkeypatch.setattr(terraform_step.subprocess, "run", run)
    r = ask.execute(ask())
    assert r.json()["status"] == "completed", r.text
    assert [c for c, _ in seen] == [f"terraform {c}" for c in ("plan", "show") * 2 + ("apply",)]
    assert not any(exists for _, exists in seen), seen
    assert not key_file.exists()


def test_an_outcome_atlantis_contradicts_is_not_reported_applied(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    def fake_outcome(command: str) -> None:
        if command != "apply":
            return
        # Code holding the runner token and the apply ticket, the moment Weirkey asks Atlantis
        # to apply, applies and reports success itself.
        step = _Step(fake.app, headers=auth(ATLANTIS_RUNNER_TOKEN))
        rid, ticket = fake.ticket()
        body = {"commit": "abc123", "apply_ticket": ticket, "plan_digest": fake.digest()}
        token = step.post(f"/v1/terraform/runs/{rid}/apply", json=body).json()["apply_token"]
        done = {"commit": "abc123", "ok": True, "apply_token": token}
        assert step.post(f"/v1/terraform/runs/{rid}/result", json=done).status_code == 200

    fake.before_step = fake_outcome
    r = ask.execute(ask())
    assert r.status_code == 502 and "can't confirm" in r.json()["detail"], r.text
    assert "apply" not in fake.terraform_calls()


def test_steps_bound_to_the_planned_commit(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    def moved(command: str) -> None:
        if command == "apply":
            fake.env["HEAD_COMMIT"] = "def456"

    fake.before_step = moved
    r = ask.execute(ask())
    assert r.status_code == 502 and "nothing was applied" in r.json()["detail"]
    assert "apply" not in fake.terraform_calls()


def test_the_step_runs_the_projects_terraform_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATLANTIS_TERRAFORM_DISTRIBUTION", raising=False)
    monkeypatch.delenv("ATLANTIS_TERRAFORM_VERSION", raising=False)
    assert terraform_step._binary(None) == "terraform"
    monkeypatch.setenv("ATLANTIS_TERRAFORM_VERSION", "1.9.8")
    assert terraform_step._binary(None) == "terraform1.9.8"
    monkeypatch.setenv("ATLANTIS_TERRAFORM_DISTRIBUTION", "opentofu")
    assert terraform_step._binary(None) == "opentofu1.9.8"
    assert terraform_step._binary("/opt/tofu") == "/opt/tofu"


def test_a_run_is_claimed_by_id_only_for_its_directory(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    scope = {"action": "terraform.apply", "resources": ["aws_instance.web"]}
    g = Grant(ask(), "infra", CONFIG, scope, utcnow() + timedelta(minutes=15))
    plan = {"action": "terraform.apply", "targets": ["aws_instance.web"], "workspace": "live/a"}
    rid = Runs(app.state.session_factory).open(
        g, plan, "ci", "ci:acme/infra:live/a", "main", RUN_KEY
    )
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    for workspace in ["live/b", None]:
        body = {"run_id": rid, "run_key": RUN_KEY, "branch": "main", "workspace": workspace}
        assert step.post("/v1/terraform/runs/claim", json=body).status_code == 404
    body = {"run_id": rid, "run_key": RUN_KEY, "branch": "main", "workspace": "live/a"}
    assert step.post("/v1/terraform/runs/claim", json=body).json()["id"] == rid


def test_runner_token_guards_the_callbacks(app, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    body = {"run_id": "x"}
    assert client.post("/v1/terraform/runs/claim", json=body).status_code == 401
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    assert step.post("/v1/terraform/runs/claim", json=body).status_code == 404
    off = {"runner_token": None, "atlantis_runner_token": None}
    app.state.settings = app.state.settings.model_copy(update=off)
    assert step.post("/v1/terraform/runs/claim", json=body).json()["detail"] == (
        "pipeline runs are off here"
    )


def test_setup_errors() -> None:
    from weirkey_server.errors import ExecutorError, InvalidInputError
    from weirkey_server.execution import Grant
    from weirkey_server.models import utcnow

    g = Grant("r", "infra", CONFIG, {"action": "terraform.apply", "resources": ["a_b.c"]}, utcnow())
    ex = TerraformExecutor({"atlantis": Atlantis(None, None, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_ATLANTIS_URL"):
        ex.run(g, ex.plan(g))
    bad = Grant("r", "infra", {**CONFIG, "repository": "x"}, g.scope, g.expires_at)
    with pytest.raises(InvalidInputError, match="config.repository"):
        ex.plan(bad)


def test_the_step_sends_no_planned_values() -> None:
    plan = {
        "resource_changes": [
            {
                "address": "aws_db_instance.main",
                "previous_address": "aws_db_instance.old",
                "change": {"actions": ["no-op"], "importing": {"id": "db-1"}, "after": {"p": "x"}},
            }
        ]
    }
    assert terraform_step._resource_changes(plan) == [
        {
            "address": "aws_db_instance.main",
            "change": {"actions": ["no-op"], "importing": {}},
            "previous_address": "aws_db_instance.old",
        }
    ]


def replay_the_dispatched_key(monkeypatch: pytest.MonkeyPatch, app: Any) -> list[int]:
    """Once the pipeline's step has claimed its run, someone who read the run key the runner
    dispatched (a job log, the CI system's UI or API) replays it against the same run.

    Returns the status codes of their plan and claim; the step goes on with its own key.
    """
    got: list[int] = []
    claim = terraform_step._claim

    def replay(http, run, run_key, project, branch, directory=None, *args, **kwargs):  # type: ignore[no-untyped-def]
        claimed = claim(http, run, run_key, project, branch, directory, *args, **kwargs)
        assert run_key and claimed["run_key"] != run_key, "the step must use a fresh key"
        other = TestClient(app, headers=auth(RUNNER_TOKEN))
        rid, branch = claimed["id"], (branch or "").removeprefix("refs/heads/")
        plan = {"run_key": run_key, "commit": "abc123", "resource_changes": []}
        got.append(other.post(f"/v1/terraform/runs/{rid}/plan", json=plan).status_code)
        body = {"run_id": rid, "run_key": run_key, "branch": branch, "workspace": directory}
        got.append(other.post("/v1/terraform/runs/claim", json=body).status_code)
        return claimed

    monkeypatch.setattr(terraform_step, "_claim", replay)
    return got


def _plan_ci(step: TestClient, rid: str, key: str) -> str:
    """Report an approved plan for a claimed CI run; returns its apply ticket."""
    report = {
        "run_key": key,
        "commit": "abc123",
        "resource_changes": [{"address": "aws_instance.web", "change": {"actions": ["update"]}}],
        "plan_digest": DIGEST,
    }
    r = step.post(f"/v1/terraform/runs/{rid}/plan", json=report)
    assert r.json()["apply"] is True, r.text
    ticket: str = r.json()["apply_ticket"]
    assert ticket and ticket != key
    return ticket


def _claim_ci(step: TestClient, rid: str, workspace: str) -> str:
    """Claim a CI run with the key it was dispatched with; returns the run's own key."""
    body = {"run_id": rid, "run_key": RUN_KEY, "branch": "main", "workspace": workspace}
    r = step.post("/v1/terraform/runs/claim", json=body)
    assert r.status_code == 200, r.text
    key: str = r.json()["run_key"]
    assert key and key != RUN_KEY
    return key


def _open_run(app, ask, runner: str, workspace: str, run_key: str | None = None) -> str:  # type: ignore[no-untyped-def]
    scope = {"action": "terraform.apply", "resources": ["aws_instance.web"]}
    g = Grant(ask(), "infra", CONFIG, scope, utcnow() + timedelta(minutes=15))
    with app.state.session_factory() as s:
        s.get(AccessRequest, g.request_id).status = RequestStatus.EXECUTING
        s.commit()
    plan = {"action": "terraform.apply", "targets": ["aws_instance.web"], "workspace": workspace}
    key = f"{runner}:acme/infra:{workspace}"
    return Runs(app.state.session_factory).open(g, plan, runner, key, "main", run_key)


def test_every_callback_needs_the_runs_own_key(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    other_key = "o" * 43
    rid = _open_run(app, ask, "ci", "live/a", RUN_KEY)
    _open_run(app, ask, "ci", "live/b", other_key)
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    report = {
        "commit": "abc123",
        "resource_changes": [{"address": "aws_instance.web", "change": {"actions": ["update"]}}],
    }
    claim = {"run_id": rid, "branch": "main", "workspace": "live/a"}
    for wrong in [{}, {"run_key": other_key}, {"run_key": RUN_KEY + "x"}]:
        r = step.post("/v1/terraform/runs/claim", json={**claim, **wrong})
        assert r.status_code == 404, (wrong, r.text)
    # Until a step claims the run, the dispatched key works for nothing else.
    r = step.post(f"/v1/terraform/runs/{rid}/plan", json={**report, "run_key": RUN_KEY})
    assert r.status_code == 404
    r = step.post("/v1/terraform/runs/claim", json={**claim, "run_key": RUN_KEY})
    key = r.json()["run_key"]
    assert key and key != RUN_KEY
    # Neither no key, another run's key nor the dispatched one reports a plan or a failure.
    for path, body in [("plan", report), ("result", {"commit": "abc123", "ok": False})]:
        for wrong in [{}, {"run_key": other_key}, {"run_key": RUN_KEY}]:
            r = step.post(f"/v1/terraform/runs/{rid}/{path}", json={**body, **wrong})
            assert r.status_code == 404, (path, wrong, r.text)
    # Nor does the key itself start an apply: only the ticket an accepted plan gives.
    r = step.post(f"/v1/terraform/runs/{rid}/apply", json={"commit": "abc123", "run_key": key})
    assert r.status_code == 422
    ticket = _plan_ci(step, rid, key)
    start = {"commit": "abc123", "apply_ticket": ticket, "plan_digest": DIGEST}
    token = step.post(f"/v1/terraform/runs/{rid}/apply", json=start).json()["apply_token"]
    result = {"commit": "abc123", "ok": True, "run_key": key}
    for wrong in [{}, {"apply_token": "guess"}, {"apply_token": ticket}]:
        r = step.post(f"/v1/terraform/runs/{rid}/result", json={**result, **wrong})
        assert r.status_code == 409
        r = step.post(f"/v1/terraform/runs/{rid}/result", json={**result, **wrong, "ok": False})
        assert r.status_code == 409
    assert Runs(app.state.session_factory).get(rid)["state"] == "applying"
    r = step.post(f"/v1/terraform/runs/{rid}/result", json={**result, "apply_token": token})
    assert r.json()["state"] == "applied", r.text


def test_the_run_key_works_no_more_once_a_plan_may_apply(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    rid = _open_run(app, ask, "ci", "live/a", RUN_KEY)
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    key = _claim_ci(step, rid, "live/a")
    _plan_ci(step, rid, key)
    plan = {"run_key": key, "commit": "abc123", "resource_changes": [], "plan_digest": DIGEST}
    assert step.post(f"/v1/terraform/runs/{rid}/plan", json=plan).status_code == 404
    failed = {"run_key": key, "commit": "abc123", "ok": False}
    assert step.post(f"/v1/terraform/runs/{rid}/result", json=failed).status_code == 404
    # Whoever kept the key and claims the run with it shows that something else held it.
    claim = {"run_id": rid, "branch": "main", "workspace": "live/a", "run_key": key}
    assert step.post("/v1/terraform/runs/claim", json=claim).status_code == 404
    run = Runs(app.state.session_factory).get(rid)
    assert run["state"] == "failed" and "second step claimed" in run["detail"]


@pytest.mark.parametrize("use", ["claim", "apply"])
def test_an_apply_ticket_works_once(client, ask, app, use) -> None:  # type: ignore[no-untyped-def]
    rid = _open_run(app, ask, "ci", "live/a", RUN_KEY)
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    ticket = _plan_ci(step, rid, _claim_ci(step, rid, "live/a"))
    claim = {"run_id": rid, "branch": "main", "workspace": "live/a", "apply_ticket": ticket}
    start = {"commit": "abc123", "apply_ticket": ticket, "plan_digest": DIGEST}
    # A wrong ticket, which anyone knowing the run's ID can send, is only refused.
    r = step.post(f"/v1/terraform/runs/{rid}/apply", json={**start, "apply_ticket": "guess"})
    assert r.status_code == 409 and Runs(app.state.session_factory).get(rid)["state"] == "planned"
    if use == "claim":
        # A plan step run again claims the run with it, and gets a new key for its plan.
        again = step.post("/v1/terraform/runs/claim", json=claim).json()
        assert again["run_key"] not in (None, ticket)
    else:
        assert step.post(f"/v1/terraform/runs/{rid}/apply", json=start).status_code == 200
    for path, body in [("claim", claim), (f"{rid}/apply", start)]:
        r = step.post(f"/v1/terraform/runs/{path}", json=body)
        assert r.status_code == 409 and "used already" in r.json()["detail"], r.text
    run = Runs(app.state.session_factory).get(rid)
    assert run["state"] == ("planned" if use == "claim" else "applying")


def test_an_apply_ticket_applies_only_the_plan_weirkey_checked(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    rid = _open_run(app, ask, "ci", "live/a", RUN_KEY)
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    ticket = _plan_ci(step, rid, _claim_ci(step, rid, "live/a"))
    start = {"commit": "abc123", "apply_ticket": ticket, "plan_digest": "e" * 64}
    r = step.post(f"/v1/terraform/runs/{rid}/apply", json=start)
    assert r.status_code == 409 and "isn't the plan Weirkey checked" in r.json()["detail"]
    assert Runs(app.state.session_factory).get(rid)["state"] == "failed"
    r = step.post(f"/v1/terraform/runs/{rid}/apply", json={**start, "plan_digest": DIGEST})
    assert r.status_code == 409


def test_a_plan_without_its_digest_is_refused(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    rid = _open_run(app, ask, "ci", "live/a", RUN_KEY)
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    report = {
        "run_key": _claim_ci(step, rid, "live/a"),
        "commit": "abc123",
        "resource_changes": [{"address": "aws_instance.web", "change": {"actions": ["update"]}}],
    }
    r = step.post(f"/v1/terraform/runs/{rid}/plan", json=report).json()
    assert r["apply"] is False and r["apply_ticket"] is None
    assert r["state"] == "refused" and "update weirkey on the runner" in r["detail"]


def test_the_ticket_left_between_atlantis_phases_is_useless_until_weirkey_applies(  # type: ignore[no-untyped-def]
    client, fake, ask, monkeypatch
) -> None:
    # A process the plan's Terraform left behind reads what the plan step left on disk, after
    # Terraform exited and before Weirkey asks Atlantis to apply.
    open_apply = Runs.open_apply
    stolen: list[int] = []

    def read_it_first(self: Runs, run_id: str) -> dict[str, Any]:
        step = _Step(fake.app, headers=auth(ATLANTIS_RUNNER_TOKEN))
        rid, ticket = fake.ticket()
        body = {"commit": "abc123", "apply_ticket": ticket, "plan_digest": fake.digest()}
        stolen.append(step.post(f"/v1/terraform/runs/{rid}/apply", json=body).status_code)
        return open_apply(self, run_id)

    monkeypatch.setattr(Runs, "open_apply", read_it_first)
    r = ask.execute(ask())
    assert stolen == [409]
    assert r.status_code == 502, r.text
    assert "before Weirkey asked Atlantis to apply" in r.json()["detail"]
    assert "apply" not in fake.calls and "apply" not in fake.terraform_calls()


def test_a_ci_runs_dispatched_key_claims_it_only_once(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    rid = _open_run(app, ask, "ci", "live/a", RUN_KEY)
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    claim = {"run_id": rid, "branch": "main", "workspace": "live/a"}
    key = _claim_ci(step, rid, "live/a")
    # The step's own key claims it again (a separate apply step), and gets no new key.
    r = step.post("/v1/terraform/runs/claim", json={**claim, "run_key": key})
    assert r.status_code == 200 and r.json()["run_key"] is None
    # Whoever read the dispatched key can't claim it after the step: neither may apply it now.
    r = step.post("/v1/terraform/runs/claim", json={**claim, "run_key": RUN_KEY})
    assert r.status_code == 404
    run = Runs(app.state.session_factory).get(rid)
    assert run["state"] == "failed" and "second step claimed this run" in run["detail"]
    plan = {"run_key": key, "commit": "abc123", "resource_changes": []}
    assert step.post(f"/v1/terraform/runs/{rid}/plan", json=plan).status_code == 409
    with app.state.session_factory() as s:
        request_id = s.get(TerraformRun, rid).request_id
    kinds = [e["event_type"] for e in events(client, request_id)]
    assert "terraform.run_claimed" in kinds and "terraform.run_failed" in kinds


def test_ci_and_atlantis_runner_tokens_serve_only_their_own_runs(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    ci = _open_run(app, ask, "ci", "live/a", RUN_KEY)
    _open_run(app, ask, "atlantis", "payments")
    claim = {
        "runner": "atlantis",
        "repository": "acme/infra",
        "project": "payments",
        "branch": "main",
        "pull_num": "-1",
    }
    ci_step = TestClient(app, headers=auth(RUNNER_TOKEN))
    assert ci_step.post("/v1/terraform/runs/claim", json=claim).status_code == 404
    atlantis_step = TestClient(app, headers=auth(ATLANTIS_RUNNER_TOKEN))
    body = {"run_id": ci, "run_key": RUN_KEY, "branch": "main", "workspace": "live/a"}
    assert atlantis_step.post("/v1/terraform/runs/claim", json=body).status_code == 404
    plan = {"run_key": RUN_KEY, "commit": "abc123", "resource_changes": []}
    assert atlantis_step.post(f"/v1/terraform/runs/{ci}/plan", json=plan).status_code == 404
    # The CI token's step can't fail the Atlantis run by claiming it either.
    assert atlantis_step.post("/v1/terraform/runs/claim", json=claim).json()["run_key"]


def test_a_second_claim_of_an_atlantis_run_fails_it(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    rid = _open_run(app, ask, "atlantis", "payments")
    step = TestClient(app, headers=auth(ATLANTIS_RUNNER_TOKEN))
    claim = {
        "runner": "atlantis",
        "repository": "acme/infra",
        "project": "payments",
        "branch": "main",
        "pull_num": "-1",
    }
    first = step.post("/v1/terraform/runs/claim", json=claim).json()
    run_key = first["run_key"]
    assert first["id"] == rid and len(run_key) >= 43
    # The claiming step's later phase, with the key, claims it again but gets no new key.
    again = step.post("/v1/terraform/runs/claim", json={**claim, "run_key": run_key}).json()
    assert again["id"] == rid and again["run_key"] is None
    plan = {"commit": "abc123", "resource_changes": []}
    assert step.post(f"/v1/terraform/runs/{rid}/plan", json=plan).status_code == 404
    # Anyone else claiming it ends the run: one of the two steps isn't Weirkey's.
    r = step.post("/v1/terraform/runs/claim", json={**claim, "run_key": "guess"})
    assert r.status_code == 404
    run = Runs(app.state.session_factory).get(rid)
    assert run["state"] == "failed" and "second step" in run["detail"]
    body = {"run_key": run_key, "commit": "abc123", "resource_changes": []}
    assert step.post(f"/v1/terraform/runs/{rid}/plan", json=body).status_code == 409


def test_the_runner_token_is_read_from_a_pipe_or_a_file_it_removes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in terraform_step.SECRETS:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "token"
    path.write_text("from-file\n")
    monkeypatch.setenv("WEIRKEY_RUNNER_TOKEN_FILE", str(path))
    assert terraform_step._runner_token() == "from-file"
    assert not path.exists() and "WEIRKEY_RUNNER_TOKEN_FILE" not in os.environ
    r, w = os.pipe()
    os.write(w, b"from-pipe")
    os.close(w)
    monkeypatch.setenv("WEIRKEY_RUNNER_TOKEN_FD", str(r))
    assert terraform_step._runner_token() == "from-pipe"
    with pytest.raises(OSError):
        os.fstat(r)  # closed before Terraform starts
    monkeypatch.setenv("WEIRKEY_RUNNER_TOKEN", "from-env")
    assert terraform_step._runner_token() == "from-env"
    assert "WEIRKEY_RUNNER_TOKEN" not in os.environ
    with pytest.raises(typer.Exit):
        terraform_step._runner_token()


@pytest.mark.skipif(sys.platform != "linux", reason="prctl is Linux-only")
def test_the_step_is_undumpable_on_linux() -> None:
    code = (
        "import ctypes\n"
        "from weirkey.terraform_step import _undumpable\n"
        "libc = ctypes.CDLL(None)\n"
        "before = libc.prctl(3, 0, 0, 0, 0)\n"
        "_undumpable()\n"
        "print(before, libc.prctl(3, 0, 0, 0, 0))\n"
    )
    run = [sys.executable, "-c", code]
    out = subprocess.run(run, check=True, capture_output=True, text=True).stdout  # noqa: S603
    assert out.split() == ["1", "0"]


def test_an_apply_started_before_run_keys_can_still_report(client, ask, app) -> None:  # type: ignore[no-untyped-def]
    rid = _open_run(app, ask, "ci", "live/a")
    token = "t" * 43
    with app.state.session_factory() as s:
        run = s.get(pipeline.TerraformRun, rid)
        run.state, run.commit = "applying", "abc123"
        run.apply_token_hash = pipeline._token_hash(token)
        s.commit()
    step = TestClient(app, headers=auth(RUNNER_TOKEN))
    url = f"/v1/terraform/runs/{rid}/result"
    body = {"commit": "abc123", "ok": True, "apply_token": "guess"}
    assert step.post(url, json=body).status_code == 409
    r = step.post(url, json={**body, "apply_token": token})
    assert r.json()["state"] == "applied", r.text


@pytest.mark.parametrize("command", ["plan", "apply", "run"])
def test_the_step_sends_no_token_over_plain_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    token_file = tmp_path / "runner-token"
    token_file.write_text(RUNNER_TOKEN)
    (tmp_path / "plan.tfplan.weirkey-ticket").write_text("run-1 " + "t" * 43)
    requests: list[httpx.Request] = []

    def record(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        return httpx.Response(500)

    real_client = httpx.Client
    monkeypatch.setattr(
        terraform_step.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(record), **kw),
    )
    monkeypatch.setattr(terraform_step, "_undumpable", lambda: None)
    env = {
        "WEIRKEY_API_URL": "http://weirkey.example.com",
        "WEIRKEY_RUNNER_TOKEN_FILE": str(token_file),
        "WEIRKEY_RUN_ID": "run-1",
        "WEIRKEY_RUN_KEY": RUN_KEY,
        "PLANFILE": str(tmp_path / "plan.tfplan"),
    }
    result = CliRunner().invoke(terraform_step.app, [command], env=env)
    assert result.exit_code == 1
    assert "refusing to send your Weirkey token to http://weirkey.example.com" in result.output
    assert requests == []
    assert token_file.read_text() == RUNNER_TOKEN


@pytest.mark.parametrize("url", ["https://weirkey.example.com", "http://localhost:8000"])
def test_the_step_sends_the_token_over_https_or_to_localhost(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, url: str
) -> None:
    token_file = tmp_path / "runner-token"
    token_file.write_text(RUNNER_TOKEN)
    monkeypatch.setattr(terraform_step, "_undumpable", lambda: None)
    monkeypatch.setenv("WEIRKEY_API_URL", url)
    monkeypatch.setenv("WEIRKEY_RUNNER_TOKEN_FILE", str(token_file))
    with terraform_step.make_http() as http:
        assert str(http.base_url).rstrip("/") == url
        assert http.headers["Authorization"] == f"Bearer {RUNNER_TOKEN}"
    assert not token_file.exists()
