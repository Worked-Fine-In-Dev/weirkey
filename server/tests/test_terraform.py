import dataclasses
import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import auth
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import (
    TerraformExecutor,
    changes,
    check,
    hcp,
    in_scope,
    parse_address,
    workspace_for,
)
from weirkey_server.terraform.hcp import HcpTerraform

CONFIG = {"runner": "hcp-terraform", "organization": "acme", "workspace": "staging"}
WEB = "https://app.terraform.io/app/acme/workspaces/staging"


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
        system_config=CONFIG if system_config is None else system_config,
        scope={
            "action": action,
            "resources": resources or ["aws_instance.web"],
            "duration_seconds": minutes * 60,
            "params": params or {},
        },
        expires_at=utcnow() + timedelta(minutes=minutes),
    )


class FakeHcp:
    """The parts of the HCP Terraform runs API Weirkey uses."""

    def __init__(
        self,
        changes: list[tuple[str, list[str]]] | None = None,
        planned: str = "planned",
        applied: str = "applied",
        plan_polls: int = 1,
        apply_polls: int = 1,
        json_output: int = 307,
        download: int = 200,
    ) -> None:
        self.json_output, self.download = json_output, download
        self.changes = changes if changes is not None else [("aws_instance.web", ["update"])]
        self.planned, self.applied = planned, applied
        self.plan_polls, self.apply_polls = plan_polls, apply_polls
        self.requests: list[httpx.Request] = []
        self.created: dict[str, Any] = {}
        self.actions: list[str] = []
        self.status = "pending"

    def run_doc(self) -> dict[str, Any]:
        confirmable = self.status in ("planned", "cost_estimated", "policy_checked")
        actions = {
            "is-confirmable": confirmable,
            "is-discardable": confirmable or self.status in ("pending", "policy_override"),
            "is-cancelable": self.status == "planning",
        }
        return {"data": {"id": "run-1", "attributes": {"status": self.status, "actions": actions}}}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        path = req.url.path
        if req.url.host == "archivist.example":
            if self.download != 200:
                return httpx.Response(self.download, text="denied")
            doc = {
                "resource_changes": [
                    {"address": a, "change": {"actions": acts}} for a, acts in self.changes
                ]
                + [{"address": "aws_iam_role.r", "change": {"actions": ["no-op"]}}]
            }
            return httpx.Response(200, json=doc)
        if path == "/api/v2/organizations/acme/workspaces/staging":
            return httpx.Response(200, json={"data": {"id": "ws-1"}})
        if path == "/api/v2/runs" and req.method == "POST":
            self.created = json.loads(req.content)["data"]
            self.status = "planning"
            return httpx.Response(201, json=self.run_doc())
        if path == "/api/v2/runs/run-1":
            if self.status == "planning":
                self.plan_polls -= 1
                if self.plan_polls <= 0:
                    plan_only = self.created["attributes"]["plan-only"]
                    self.status = "planned_and_finished" if plan_only else self.planned
            elif self.status == "applying":
                self.apply_polls -= 1
                if self.apply_polls <= 0:
                    self.status = self.applied
            return httpx.Response(200, json=self.run_doc())
        if path == "/api/v2/runs/run-1/plan/json-output":
            if self.json_output != 307:
                return httpx.Response(self.json_output, json={"errors": [{"title": "forbidden"}]})
            return httpx.Response(307, headers={"location": "https://archivist.example/p?sig=x"})
        if path.startswith("/api/v2/runs/run-1/actions/"):
            action = path.rsplit("/", 1)[1]
            self.actions.append(action)
            self.status = {"apply": "applying", "discard": "discarded", "cancel": "canceled"}[
                action
            ]
            return httpx.Response(202)
        return httpx.Response(404, json={"errors": [{"status": "404", "title": "not found"}]})


def executor(fake: FakeHcp, token: str | None = "tok") -> TerraformExecutor:  # noqa: S107
    runner = HcpTerraform(token, transport=httpx.MockTransport(fake), sleep=lambda s: None)
    return TerraformExecutor({runner.name: runner})


def run(fake: FakeHcp, g: Grant | None = None) -> dict[str, Any]:
    ex = executor(fake)
    g = g or grant()
    return ex.run(g, ex.plan(g))


@pytest.mark.parametrize(
    "ref",
    [
        "aws_instance.web",
        'aws_instance.web["a"]',
        "aws_instance.web[0]",
        "module.app.aws_instance.web",
        'module.app["eu"].module.db.aws_db_instance.main',
        "module.data.module.app",
        'module.app["api.data.prod"].aws_instance.web',
        'aws_instance.web["x.data.y"]',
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
        'module.app["a.b"].data.aws_ami.ubuntu',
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


def test_workspace_must_be_set_and_allowed() -> None:
    assert workspace_for(grant()) == "staging"
    cfg = {**CONFIG, "workspaces": ["staging", "qa"]}
    assert workspace_for(grant(params={"workspace": "qa"}, system_config=cfg)) == "qa"
    with pytest.raises(InvalidInputError, match="not allowed"):
        workspace_for(grant(params={"workspace": "prod"}, system_config=cfg))
    for bad in ("../x", "a/../b", "/abs", "a:b"):
        with pytest.raises(InvalidInputError, match="invalid"):
            workspace_for(grant(params={"workspace": bad}))
    live = {**CONFIG, "workspace": "live/payments.v2"}
    assert workspace_for(grant(system_config=live)) == "live/payments.v2"
    with pytest.raises(InvalidInputError, match="no workspace set"):
        workspace_for(grant(system_config={"runner": "hcp-terraform", "organization": "acme"}))


def test_workspaces_must_be_a_list_of_names() -> None:
    # A string would make the allowlist a substring match: "payments" is in "payments-staging".
    for bad in ("payments-staging", ("payments-staging",), ["payments-staging", None]):
        cfg = {**CONFIG, "workspace": "payments-staging", "workspaces": bad}
        for ws in ("payments", "payments-staging"):
            with pytest.raises(InvalidInputError, match="must be a list of names"):
                workspace_for(grant(params={"workspace": ws}, system_config=cfg))
    listed = {**CONFIG, "workspace": "payments-staging", "workspaces": ["payments-staging"]}
    assert workspace_for(grant(params={"workspace": "payments-staging"}, system_config=listed)) == (
        "payments-staging"
    )
    with pytest.raises(InvalidInputError, match="not allowed"):
        workspace_for(grant(params={"workspace": "payments"}, system_config=listed))


def test_plan_describes_the_run() -> None:
    g = grant(resources=["aws_instance.web", "aws_instance.db", "aws_instance.web"])
    assert executor(FakeHcp()).plan(g) == {
        "executor": "terraform",
        "mode": "run",
        "action": "terraform.apply",
        "runner": "hcp-terraform",
        "workspace": "staging",
        "targets": ["aws_instance.db", "aws_instance.web"],
        "organization": "acme",
    }


@pytest.mark.parametrize(
    ("cfg", "match"),
    [
        ({"workspace": "staging", "organization": "acme"}, "config.runner must be one of"),
        ({**CONFIG, "runner": "jenkins"}, "hcp-terraform"),
        ({"runner": "hcp-terraform", "workspace": "staging"}, "no organization"),
    ],
)
def test_plan_needs_a_known_runner_and_its_settings(cfg: dict[str, Any], match: str) -> None:
    with pytest.raises(InvalidInputError, match=match):
        executor(FakeHcp()).plan(grant(system_config=cfg))


def test_unknown_actions_and_credentials_are_refused() -> None:
    ex = executor(FakeHcp())
    with pytest.raises(InvalidInputError, match="does not support"):
        ex.plan(grant(action="terraform.import"))
    with pytest.raises(InvalidInputError, match="use execute"):
        ex.issue(grant(), {})


def test_apply_confirms_the_checked_run() -> None:
    fake = FakeHcp(plan_polls=3, apply_polls=2)
    g = grant(resources=["aws_instance.web", "aws_instance.db"])
    assert run(fake, g) == {
        "run": "run-1",
        "url": f"{WEB}/runs/run-1",
        "applied": True,
        "changes": [{"address": "aws_instance.web", "actions": ["update"]}],
    }
    attrs = fake.created["attributes"]
    assert attrs["target-addrs"] == ["aws_instance.db", "aws_instance.web"]
    assert attrs["auto-apply"] is False and attrs["plan-only"] is False
    assert attrs["is-destroy"] is False and g.request_id in attrs["message"]
    assert fake.created["relationships"]["workspace"]["data"]["id"] == "ws-1"
    assert fake.actions == ["apply"]


def test_token_never_goes_to_the_plan_download() -> None:
    fake = FakeHcp()
    run(fake)
    for req in fake.requests:
        expected = req.url.host == "app.terraform.io"
        assert ("authorization" in req.headers) is expected


def test_changes_outside_the_approval_are_discarded() -> None:
    fake = FakeHcp([("aws_instance.web", ["update"]), ("aws_instance.db", ["update"])])
    with pytest.raises(ExecutorError, match="outside the approval: aws_instance.db"):
        run(fake)
    assert fake.actions == ["discard"]


@pytest.mark.parametrize("actions", [["delete"], ["delete", "create"], ["create", "delete"]])
def test_apply_never_deletes_or_replaces(actions: list[str]) -> None:
    fake = FakeHcp([("aws_instance.web", actions)])
    with pytest.raises(ExecutorError, match="may not make these changes"):
        run(fake)
    assert fake.actions == ["discard"]


def test_destroy_only_deletes() -> None:
    fake = FakeHcp([("aws_instance.web", ["delete"])])
    assert run(fake, grant(action="terraform.destroy"))["applied"] is True
    assert fake.created["attributes"]["is-destroy"] is True
    fake = FakeHcp([("aws_instance.web", ["update"])])
    with pytest.raises(ExecutorError, match="may not make"):
        run(fake, grant(action="terraform.destroy"))


def test_plan_action_never_applies() -> None:
    fake = FakeHcp([("aws_instance.web", ["delete"])])
    out = run(fake, grant(action="terraform.plan"))
    assert out["applied"] is False and out["changes"][0]["actions"] == ["delete"]
    assert fake.created["attributes"]["plan-only"] is True
    assert fake.actions == []


def test_nothing_to_change_applies_nothing() -> None:
    fake = FakeHcp([], planned="planned_and_finished")
    assert run(fake)["applied"] is False
    assert fake.actions == []


@pytest.mark.parametrize("status", ["errored", "canceled"])
def test_failed_plan_fails_the_request(status: str) -> None:
    with pytest.raises(ExecutorError, match=f"run ended {status}"):
        run(FakeHcp(planned=status))


def test_policy_override_is_discarded_not_applied() -> None:
    fake = FakeHcp(planned="policy_override")
    with pytest.raises(ExecutorError, match="policy check failed"):
        run(fake)
    assert fake.actions == ["discard"]


def test_plan_not_done_by_the_window_end_is_cancelled() -> None:
    fake = FakeHcp(plan_polls=10**6)
    with pytest.raises(ExecutorError, match="window ended before"):
        run(fake, grant(minutes=0))
    assert fake.actions == ["cancel"]


def test_failed_apply_fails_the_request() -> None:
    with pytest.raises(ExecutorError, match="apply ended errored"):
        run(FakeHcp(applied="errored"))


def test_apply_still_running_is_left_to_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hcp, "MARGIN", timedelta(hours=1))  # no time left to wait for the apply
    fake = FakeHcp(apply_polls=10**6)
    out = run(fake)
    assert out["applied"] is False and out["status"] == "applying"
    assert fake.actions == ["apply"]


def test_missing_token_or_workspace_fails_clearly() -> None:
    ex = executor(FakeHcp(), token=None)
    with pytest.raises(ExecutorError, match="WEIRKEY_HCP_TERRAFORM_TOKEN"):
        ex.run(grant(), ex.plan(grant()))
    cfg = {**CONFIG, "workspace": "nope"}
    with pytest.raises(ExecutorError, match="404 not found, or the token can't see it"):
        run(FakeHcp(), grant(system_config=cfg))


def test_execute_through_the_api(client: TestClient, app, make_actor) -> None:  # type: ignore[no-untyped-def]
    app.state.executors = {"terraform": executor(FakeHcp())}
    system = client.post(
        "/v1/systems",
        json={
            "name": "staging-infra",
            "kind": "terraform",
            "environment": "staging",
            "config": CONFIG,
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
    assert executed[0]["payload"]["applied"] is True
    assert executed[0]["payload"]["url"] == f"{WEB}/runs/run-1"


@pytest.mark.parametrize("fake", [FakeHcp(json_output=403), FakeHcp(download=403)])
def test_unreadable_plan_is_discarded_and_its_url_kept_secret(fake: FakeHcp) -> None:
    with pytest.raises(ExecutorError) as exc:
        run(fake)
    assert "sig=" not in exc.value.detail and "archivist" not in exc.value.detail
    assert fake.actions == ["discard"]


def test_window_ending_while_checking_discards_the_run() -> None:
    fake = FakeHcp()
    with pytest.raises(ExecutorError, match="window ended"):
        run(fake, grant(minutes=0))
    assert fake.actions == ["discard"]


def test_cancel_before_confirm_discards_the_run() -> None:
    fake = FakeHcp()
    g = dataclasses.replace(grant(), cancelled=lambda: True)
    with pytest.raises(ExecutorError, match="cancelled before Weirkey confirmed"):
        run(fake, g)
    assert fake.actions == ["discard"]


def test_failed_cancel_check_discards_the_run() -> None:
    def broken() -> bool:
        raise RuntimeError("database unavailable")

    fake = FakeHcp()
    with pytest.raises(RuntimeError):
        run(fake, dataclasses.replace(grant(), cancelled=broken))
    assert fake.actions == ["discard"]


def test_window_ending_during_cancel_check_discards_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow_check() -> bool:
        later = utcnow() + timedelta(hours=1)
        monkeypatch.setattr("weirkey_server.terraform.hcp.utcnow", lambda: later)
        return False

    fake = FakeHcp()
    with pytest.raises(ExecutorError, match="window ended before Weirkey finished"):
        run(fake, dataclasses.replace(grant(), cancelled=slow_check))
    assert fake.actions == ["discard"]


def test_imports_and_moves_count_as_changes() -> None:
    found = changes(
        {
            "resource_changes": [
                {"address": "aws_s3_bucket.a", "change": {"actions": ["no-op"], "importing": {}}},
                {
                    "address": "aws_instance.new",
                    "previous_address": "aws_instance.old",
                    "change": {"actions": ["no-op"]},
                },
            ]
        }
    )
    assert found == [
        {"address": "aws_s3_bucket.a", "actions": ["import"]},
        {
            "address": "aws_instance.new",
            "actions": ["move"],
            "previous_address": "aws_instance.old",
        },
    ]
    check(found, ["aws_s3_bucket.a", "aws_instance"], "terraform.apply")
    with pytest.raises(ExecutorError, match="aws_instance.old"):
        check(found, ["aws_s3_bucket.a", "aws_instance.new"], "terraform.apply")
    with pytest.raises(ExecutorError, match="may not make"):
        check(found, ["aws_s3_bucket.a", "aws_instance"], "terraform.destroy")
