import json
import os
import shutil
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import auth
from weirkey_server import terraform
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import (
    TerraformExecutor,
    in_scope,
    parse_address,
    run_command,
    workspace_for,
)


def grant(
    action: str = "terraform.apply",
    resources: list[str] | None = None,
    params: dict[str, Any] | None = None,
    system_config: dict[str, Any] | None = None,
    minutes: int = 15,
) -> Grant:
    return Grant(
        request_id=str(uuid.uuid4()),
        system_name="staging-infra",
        system_config={"working_dir": "app"} if system_config is None else system_config,
        scope={
            "action": action,
            "resources": resources or ["aws_instance.web"],
            "duration_seconds": minutes * 60,
            "params": params or {},
        },
        expires_at=utcnow() + timedelta(minutes=minutes),
    )


class FakeTerraform:
    def __init__(self, changes: list[tuple[str, list[str]]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.env: dict[str, str] = {}
        self.changes = changes or []

    def __call__(self, args: list[str], cwd: Path, env: dict[str, str], timeout: float) -> str:
        assert timeout > 0
        self.calls.append(args[1:])
        self.env = env
        if args[1] == "show":
            rcs = [{"address": a, "change": {"actions": acts}} for a, acts in self.changes]
            return json.dumps({"resource_changes": rcs})
        return ""

    def commands(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "app").mkdir()
    return tmp_path


def executor(root: Path, fake: FakeTerraform) -> TerraformExecutor:
    return TerraformExecutor("terraform", str(root), runner=fake)


@pytest.mark.parametrize(
    "ref",
    [
        "aws_instance.web",
        'aws_instance.web["a"]',
        "aws_instance.web[0]",
        "module.app.aws_instance.web",
        'module.app["eu"].module.db.aws_db_instance.main',
    ],
)
def test_resource_addresses(ref: str) -> None:
    assert parse_address(ref) == ref


@pytest.mark.parametrize(
    "ref",
    [
        "aws_instance",
        "data.aws_ami.ubuntu",
        "module.app.data.aws_ami.ubuntu",
        "aws_instance.*",
        "-lock=false",
        "aws_instance.web -destroy",
        'aws_instance.web["a"]]',
        "deployment/payments",
    ],
)
def test_unsupported_addresses(ref: str) -> None:
    with pytest.raises(InvalidInputError):
        parse_address(ref)


def test_scope_covers_instances_and_module_contents() -> None:
    approved = ["aws_instance.web", "module.app"]
    for ok in ("aws_instance.web", "aws_instance.web[1]", "module.app.aws_s3_bucket.b"):
        assert in_scope(ok, approved)
    for outside in ("aws_instance.web2", "module.application.x.y", "aws_instance.db"):
        assert not in_scope(outside, approved)


def test_workspace_must_be_allowed() -> None:
    assert workspace_for(grant()) == "default"
    cfg = {"working_dir": "app", "workspace": "staging", "workspaces": ["staging", "qa"]}
    assert workspace_for(grant(params={"workspace": "qa"}, system_config=cfg)) == "qa"
    with pytest.raises(InvalidInputError, match="not allowed"):
        workspace_for(grant(params={"workspace": "prod"}, system_config=cfg))
    with pytest.raises(InvalidInputError, match="invalid"):
        workspace_for(grant(params={"workspace": "../x"}))


def test_plan_needs_a_root_and_a_working_dir_inside_it(root: Path) -> None:
    with pytest.raises(InvalidInputError, match="WEIRKEY_TERRAFORM_ROOT"):
        TerraformExecutor().plan(grant())
    tf = executor(root, FakeTerraform())
    with pytest.raises(InvalidInputError, match="no working_dir"):
        tf.plan(grant(system_config={}))
    for escape in ("..", "../other", "/etc"):
        with pytest.raises(InvalidInputError, match="outside"):
            tf.plan(grant(system_config={"working_dir": escape}))


def test_plan_describes_the_run(root: Path) -> None:
    resources = ["module.app.aws_instance.web", "aws_instance.db", "aws_instance.db"]
    plan = executor(root, FakeTerraform()).plan(grant(resources=resources))
    assert plan == {
        "executor": "terraform",
        "mode": "run",
        "action": "terraform.apply",
        "working_dir": str(root / "app"),
        "workspace": "default",
        "targets": ["aws_instance.db", "module.app.aws_instance.web"],
    }


def test_unknown_actions_and_credentials_are_refused(root: Path) -> None:
    tf = executor(root, FakeTerraform())
    with pytest.raises(InvalidInputError, match="does not support"):
        tf.plan(grant(action="terraform.import"))
    with pytest.raises(InvalidInputError, match="issues no credentials"):
        tf.issue(grant(), tf.plan(grant()))


def test_apply_runs_the_checked_saved_plan(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEIRKEY_EVIDENCE_KEY", "secret")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    fake = FakeTerraform([("aws_instance.web", ["update"]), ("aws_s3_bucket.logs", ["no-op"])])
    tf = executor(root, fake)
    g = grant(params={"workspace": "default"})
    result = tf.run(g, tf.plan(g))
    assert result == {
        "workspace": "default",
        "changes": [{"address": "aws_instance.web", "actions": ["update"]}],
        "applied": True,
    }
    assert fake.commands() == ["init", "plan", "show", "apply"]
    plan_args, apply_args = fake.calls[1], fake.calls[3]
    assert "-target=aws_instance.web" in plan_args
    assert "-destroy" not in plan_args
    planfile = next(a for a in plan_args if a.startswith("-out=")).removeprefix("-out=")
    assert apply_args[-1] == planfile
    assert fake.env["TF_WORKSPACE"] == "default"
    assert fake.env["TF_IN_AUTOMATION"] == "1"
    assert fake.env["AWS_REGION"] == "us-east-1"
    assert "WEIRKEY_EVIDENCE_KEY" not in fake.env


def test_changes_outside_the_approval_are_never_applied(root: Path) -> None:
    fake = FakeTerraform([("aws_instance.web", ["update"]), ("aws_iam_role.admin", ["create"])])
    tf = executor(root, fake)
    with pytest.raises(ExecutorError, match="outside the approval: aws_iam_role.admin"):
        tf.run(grant(), tf.plan(grant()))
    assert "apply" not in fake.commands()


@pytest.mark.parametrize("actions", [["delete"], ["delete", "create"], ["create", "delete"]])
def test_apply_never_deletes_or_replaces(root: Path, actions: list[str]) -> None:
    fake = FakeTerraform([("aws_instance.web", actions)])
    tf = executor(root, fake)
    with pytest.raises(ExecutorError, match="may not make these changes"):
        tf.run(grant(), tf.plan(grant()))
    assert "apply" not in fake.commands()


def test_destroy_only_deletes(root: Path) -> None:
    fake = FakeTerraform([("aws_instance.web", ["delete"])])
    tf = executor(root, fake)
    g = grant(action="terraform.destroy")
    assert tf.run(g, tf.plan(g))["applied"] is True
    assert "-destroy" in fake.calls[1]
    fake = FakeTerraform([("aws_instance.web", ["create"])])
    tf = executor(root, fake)
    with pytest.raises(ExecutorError, match="may not make"):
        tf.run(g, tf.plan(g))


def test_plan_action_never_applies(root: Path) -> None:
    fake = FakeTerraform([("aws_instance.web", ["delete", "create"])])
    tf = executor(root, fake)
    g = grant(action="terraform.plan")
    result = tf.run(g, tf.plan(g))
    assert result["applied"] is False
    assert result["changes"] == [{"address": "aws_instance.web", "actions": ["delete", "create"]}]
    assert fake.commands() == ["init", "plan", "show"]


def test_nothing_to_change_applies_nothing(root: Path) -> None:
    fake = FakeTerraform([("aws_instance.web", ["no-op"])])
    tf = executor(root, fake)
    assert tf.run(grant(), tf.plan(grant())) == {
        "workspace": "default",
        "changes": [],
        "applied": False,
    }
    assert "apply" not in fake.commands()


def test_run_refuses_after_the_window(root: Path) -> None:
    fake = FakeTerraform()
    tf = executor(root, fake)
    g = grant(minutes=-10)
    with pytest.raises(ExecutorError, match="window has ended"):
        tf.run(g, tf.plan(g))
    assert fake.calls == []


def test_missing_working_dir_fails_the_run(root: Path) -> None:
    tf = executor(root, FakeTerraform())
    g = grant(system_config={"working_dir": "gone"})
    with pytest.raises(ExecutorError, match="does not exist"):
        tf.run(g, tf.plan(g))


def test_failed_command_reports_its_error(tmp_path: Path) -> None:
    script = tmp_path / "fake-tf"
    script.write_text("#!/bin/sh\necho 'Error: no credentials' >&2\nexit 1\n")
    script.chmod(0o755)
    with pytest.raises(ExecutorError, match="terraform plan failed: Error: no credentials"):
        run_command([str(script), "plan"], tmp_path, dict(os.environ), 5)


def test_slow_command_is_interrupted(tmp_path: Path) -> None:
    script = tmp_path / "fake-tf"
    script.write_text("#!/bin/sh\nexec sleep 30\n")
    script.chmod(0o755)
    with pytest.raises(ExecutorError, match="did not finish"):
        run_command([str(script), "apply"], tmp_path, dict(os.environ), 0.5)


def test_interrupt_reaches_programs_terraform_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(terraform, "STOP_SECONDS", 0.5)
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "fake-tf"
    # A background child of a non-interactive shell ignores SIGINT, like a stubborn provisioner.
    script.write_text(f"#!/bin/sh\nsleep 30 &\necho $! > {pidfile}\nwait\n")
    script.chmod(0o755)
    with pytest.raises(ExecutorError, match="did not finish"):
        run_command([str(script), "apply"], tmp_path, dict(os.environ), 0.5)
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the provisioner outlived the run")


def test_busy_working_dir_fails_instead_of_waiting(root: Path) -> None:
    fake = FakeTerraform([("aws_instance.web", ["update"])])
    tf = executor(root, fake)
    g = grant()
    p = tf.plan(g)
    with tf._lock(Path(p["working_dir"])), pytest.raises(ExecutorError, match="another"):
        tf.run(g, p)
    assert fake.calls == []
    tf.run(g, p)
    assert fake.commands() == ["init", "plan", "show", "apply"]


def test_init_leaves_the_configuration_alone(root: Path) -> None:
    fake = FakeTerraform()
    tf = executor(root, fake)
    g = grant()
    tf.run(g, tf.plan(g))
    assert "-lockfile=readonly" in fake.calls[0]
    assert not Path(fake.env["TF_DATA_DIR"]).is_relative_to(root)


def test_execute_through_the_api(client: TestClient, app, make_actor, root: Path) -> None:  # type: ignore[no-untyped-def]
    fake = FakeTerraform([("aws_instance.web", ["update"])])
    app.state.executors = {"terraform": executor(root, fake)}
    system = client.post(
        "/v1/systems",
        json={
            "name": "staging-infra",
            "kind": "terraform",
            "environment": "staging",
            "config": {"working_dir": "app"},
        },
    ).json()
    dev, lead = make_actor("dev"), make_actor("lead")
    scope = {
        "action": "terraform.apply",
        "resources": ["aws_instance.web"],
        "duration_seconds": 900,
    }
    rid = client.post(
        "/v1/requests",
        json={"system_id": system["id"], "scope": scope},
        headers=auth(dev["token"]),
    ).json()["id"]
    r = client.post(
        f"/v1/requests/{rid}/approvals", json={"verdict": "approve"}, headers=auth(lead["token"])
    )
    assert r.json()["status"] == "approved", r.text
    assert (
        client.post(f"/v1/requests/{rid}/credentials", headers=auth(dev["token"])).status_code
        == 409
    )

    r = client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    events = client.get("/v1/evidence", params={"request_id": rid}).json()
    executed = [e for e in events if e["event_type"] == "action.executed"]
    assert executed[0]["payload"]["changes"] == [
        {"address": "aws_instance.web", "actions": ["update"]}
    ]


# Against a real Terraform or OpenTofu binary. terraform_data is built in, so no provider
# downloads are needed.
BINARY = (
    os.environ.get("WEIRKEY_TEST_TERRAFORM_BIN")
    or shutil.which("terraform")
    or shutil.which("tofu")
)
MODULE = """
resource "terraform_data" "a" { input = "a" }
resource "terraform_data" "b" { input = "b" }
resource "terraform_data" "c" {
  input = "c"
  depends_on = [terraform_data.b]
}
"""


@pytest.mark.skipif(BINARY is None, reason="needs terraform or tofu")
def test_real_terraform(root: Path) -> None:
    (root / "app" / "main.tf").write_text(MODULE)
    tf = TerraformExecutor(str(BINARY), str(root))

    def run(action: str, resources: list[str]) -> dict[str, Any]:
        g = grant(action=action, resources=resources)
        return tf.run(g, tf.plan(g))

    def state() -> set[str]:
        doc = json.loads((root / "app" / "terraform.tfstate").read_text())
        return {f"{r['type']}.{r['name']}" for r in doc["resources"]}

    assert run("terraform.plan", ["terraform_data.a"])["changes"] == [
        {"address": "terraform_data.a", "actions": ["create"]}
    ]
    assert not (root / "app" / "terraform.tfstate").exists()

    assert run("terraform.apply", ["terraform_data.a"])["applied"] is True
    assert state() == {"terraform_data.a"}

    # Targeting c also plans its dependency b, which wasn't approved.
    with pytest.raises(ExecutorError, match="outside the approval: terraform_data.b"):
        run("terraform.apply", ["terraform_data.c"])
    assert state() == {"terraform_data.a"}

    assert run("terraform.apply", ["terraform_data.a"])["applied"] is False
    assert run("terraform.destroy", ["terraform_data.a"])["applied"] is True
    assert state() == set()
