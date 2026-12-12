import dataclasses
import json
import re
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from weirkey_server.errors import ExecutorError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import TerraformExecutor, spacelift
from weirkey_server.terraform.spacelift import Spacelift

CONFIG = {"runner": "spacelift", "workspace": "payments-staging"}
ENDPOINT = "https://acme.app.spacelift.io"
URL = f"{ENDPOINT}/stack/payments-staging/run/run-1"


def grant(
    action: str = "terraform.apply", resources: list[str] | None = None, minutes: int = 15
) -> Grant:
    return Grant(
        request_id=str(uuid.uuid4()),
        system_name="payments-staging",
        system_config=CONFIG,
        scope={
            "action": action,
            "resources": resources or ["aws_instance.web"],
            "duration_seconds": minutes * 60,
            "params": {},
        },
        expires_at=utcnow() + timedelta(minutes=minutes),
    )


class FakeSpacelift:
    """The parts of Spacelift's GraphQL API Weirkey uses. The full plan changes more than the
    targeted replan, as it would on a real stack."""

    def __init__(
        self,
        targeted: list[tuple[str, str]] | None = None,
        full: list[tuple[str, str]] | None = None,
        autodeploy: bool = False,
        can_confirm: bool = True,
        applied: str = "FINISHED",
        polls: int = 1,
        apply_polls: int = 1,
        failed_plan: str | None = None,
        replan_refused: bool = False,
        moved: dict[str, str] | None = None,
    ) -> None:
        self.replan_refused = replan_refused
        self.moved = moved or {}
        self.targeted = targeted if targeted is not None else [("aws_instance.web", "CHANGE")]
        self.full = full if full is not None else [*self.targeted, ("aws_instance.db", "CHANGE")]
        self.autodeploy, self.can_confirm, self.applied = autodeploy, can_confirm, applied
        self.polls, self.apply_polls, self.failed_plan = polls, apply_polls, failed_plan
        self.state = "NONE"
        self.history: list[str] = []
        self.ops: list[str] = []
        self.targets: list[str] | None = None
        self.requests: list[httpx.Request] = []
        self.left = 0
        self.run_type = ""

    def move(self, state: str) -> None:
        self.state = state
        self.history.append(state)

    def run(self) -> dict[str, Any]:
        return {
            "id": "run-1",
            "state": self.state,
            "canConfirm": self.state == "UNCONFIRMED" and self.can_confirm,
            "history": [{"state": s} for s in self.history],
        }

    def plan_done(self) -> None:
        if self.failed_plan:
            self.move(self.failed_plan)
            return
        changes = self.targeted if self.targets is not None else self.full
        # A proposed run ends after planning; it is never confirmed.
        self.move("UNCONFIRMED" if changes and self.run_type == "TRACKED" else "FINISHED")

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        body = json.loads(req.content)
        q, v = body["query"], body["variables"]
        if "apiKeyUser" in q:
            if v != {"id": "key", "secret": "shh"}:
                return httpx.Response(200, json={"data": {"apiKeyUser": None}})
            valid = int(utcnow().timestamp()) + 3600
            return httpx.Response(
                200, json={"data": {"apiKeyUser": {"jwt": "jwt", "validUntil": valid}}}
            )
        assert req.headers["authorization"] == "Bearer jwt"
        if "autodeploy" in q:
            stack = {"autodeploy": self.autodeploy} if v["stack"] == "payments-staging" else None
            return httpx.Response(200, json={"data": {"stack": stack}})
        name = next(
            (
                n
                for n in (
                    "runTrigger",
                    "runTargetedReplan",
                    "runConfirm",
                    "runDiscard",
                    "runCancel",
                    "runStop",
                )
                if n in q
            ),
            None,
        )
        if name:
            self.ops.append(name)
            if name == "runTrigger":
                self.run_type = re.search(r"runType: (\w+)", q).group(1)  # type: ignore[union-attr]
                self.move("QUEUED")
                self.left = self.polls
            elif name == "runTargetedReplan":
                if self.replan_refused:
                    return httpx.Response(200, json={"errors": [{"message": "needs Business"}]})
                if self.state != "UNCONFIRMED":
                    return httpx.Response(200, json={"errors": [{"message": "not unconfirmed"}]})
                self.targets = v["targets"]
                self.move("REPLAN_REQUESTED")
                self.left = self.polls
            elif name == "runConfirm":
                self.move("CONFIRMED")
                self.left = self.apply_polls
            else:
                self.move(
                    {"runDiscard": "DISCARDED", "runCancel": "CANCELED", "runStop": "STOPPED"}[name]
                )
            return httpx.Response(200, json={"data": {name: self.run()}})
        if "changesV3" in q:
            changes = self.targeted if self.targets is not None else self.full
            res = [
                {"address": a, "previousAddress": self.moved.get(a), "metadata": {"type": t}}
                for a, t in changes
            ]
            res.append({"address": "aws_iam_role.r", "metadata": {"type": "NOOP"}})
            return httpx.Response(
                200, json={"data": {"stack": {"run": {"changesV3": [{"resources": res}]}}}}
            )
        if "run(id: $run)" in q:
            if self.state in ("QUEUED", "REPLAN_REQUESTED", "CONFIRMED"):
                self.left -= 1
                if self.left <= 0:
                    if self.state == "CONFIRMED":
                        self.move(self.applied)
                    else:
                        self.plan_done()
            return httpx.Response(200, json={"data": {"stack": {"run": self.run()}}})
        raise AssertionError(q)


def executor(fake: FakeSpacelift, secret: str | None = "shh") -> TerraformExecutor:  # noqa: S107
    runner = Spacelift(
        ENDPOINT, "key", secret, transport=httpx.MockTransport(fake), sleep=lambda s: None
    )
    return TerraformExecutor({runner.name: runner})


def run(fake: FakeSpacelift, g: Grant | None = None) -> dict[str, Any]:
    ex = executor(fake)
    g = g or grant()
    return ex.run(g, ex.plan(g))


def test_apply_confirms_the_checked_targeted_replan() -> None:
    fake = FakeSpacelift(polls=3, apply_polls=2)
    assert run(fake, grant(resources=["aws_instance.web", "aws_instance.cache"])) == {
        "run": "run-1",
        "url": URL,
        "applied": True,
        "changes": [{"address": "aws_instance.web", "actions": ["update"]}],
    }
    assert fake.targets == ["aws_instance.cache", "aws_instance.web"]
    assert fake.ops == ["runTrigger", "runTargetedReplan", "runConfirm"]
    assert fake.run_type == "TRACKED"


def test_waits_for_the_replan_not_the_first_plan() -> None:
    # The replan doesn't leave UNCONFIRMED in the history until its new plan is ready.
    fake = FakeSpacelift(polls=4)
    run(fake)
    assert fake.history.count("UNCONFIRMED") == 2


def test_changes_outside_the_approval_are_discarded() -> None:
    fake = FakeSpacelift([("aws_instance.web", "CHANGE"), ("aws_instance.db", "CHANGE")])
    with pytest.raises(ExecutorError, match="outside the approval: aws_instance.db"):
        run(fake)
    assert fake.ops[-1] == "runDiscard" and "runConfirm" not in fake.ops


@pytest.mark.parametrize(
    "kind",
    [
        "DELETE",
        "REPLACE_CREATE_BEFORE_DESTROY",
        "REPLACE_DESTROY_BEFORE_CREATE",
        "FORGET",
    ],
)
def test_apply_only_creates_and_updates(kind: str) -> None:
    fake = FakeSpacelift([("aws_instance.web", kind)])
    with pytest.raises(ExecutorError, match="may not make these changes"):
        run(fake)
    assert fake.ops[-1] == "runDiscard"


@pytest.mark.parametrize("kind", ["NOOP", "CHANGE"])
def test_moves_from_outside_the_approval_are_discarded(kind: str) -> None:
    fake = FakeSpacelift(
        [("aws_s3_bucket.scratch", kind)], moved={"aws_s3_bucket.scratch": "aws_s3_bucket.prod"}
    )
    with pytest.raises(ExecutorError, match="outside the approval: aws_s3_bucket.prod"):
        run(fake, grant(resources=["aws_s3_bucket.scratch"]))
    assert fake.ops[-1] == "runDiscard" and "runConfirm" not in fake.ops


def test_moves_within_the_approval_are_checked_and_confirmed() -> None:
    fake = FakeSpacelift(
        [("aws_s3_bucket.new", "NOOP")], moved={"aws_s3_bucket.new": "aws_s3_bucket.old"}
    )
    out = run(fake, grant(resources=["aws_s3_bucket.new", "aws_s3_bucket.old"]))
    assert out["changes"] == [
        {
            "address": "aws_s3_bucket.new",
            "actions": ["move"],
            "previous_address": "aws_s3_bucket.old",
        }
    ]
    assert fake.ops[-1] == "runConfirm"
    with pytest.raises(ExecutorError, match="may not make"):
        run(
            fake,
            grant(action="terraform.destroy", resources=["aws_s3_bucket.new", "aws_s3_bucket.old"]),
        )


@pytest.mark.parametrize("kind", ["MOVE", "IMPORT", "SOMETHING_NEW"])
@pytest.mark.parametrize("action", ["terraform.apply", "terraform.destroy"])
def test_unknown_change_types_are_refused(kind: str, action: str) -> None:
    fake = FakeSpacelift([("aws_instance.web", kind)])
    with pytest.raises(
        ExecutorError, match=f"may not make these changes: aws_instance.web \\(unknown:{kind}\\)"
    ):
        run(fake, grant(action=action))
    assert fake.ops[-1] == "runDiscard" and "runConfirm" not in fake.ops


def test_plan_action_leaves_out_moves_from_outside_the_approval() -> None:
    fake = FakeSpacelift(
        full=[("aws_instance.web", "NOOP")], moved={"aws_instance.web": "aws_instance.db"}
    )
    out = run(fake, grant(action="terraform.plan"))
    assert out["changes"] == [] and out["other_changes"] == 1


def test_destroy_only_deletes() -> None:
    fake = FakeSpacelift([("aws_instance.web", "DELETE")])
    assert run(fake, grant(action="terraform.destroy"))["applied"] is True
    fake = FakeSpacelift([("aws_instance.web", "ADD")])
    with pytest.raises(ExecutorError, match="may not make"):
        run(fake, grant(action="terraform.destroy"))


def test_plan_action_uses_a_proposed_run() -> None:
    fake = FakeSpacelift(full=[("aws_instance.web", "DELETE"), ("aws_instance.db", "CHANGE")])
    out = run(fake, grant(action="terraform.plan"))
    assert out == {
        "run": "run-1",
        "url": URL,
        "applied": False,
        "changes": [{"address": "aws_instance.web", "actions": ["delete"]}],
        "other_changes": 1,
    }
    assert fake.run_type == "PROPOSED" and fake.ops == ["runTrigger"]


def test_plan_action_works_on_autodeploy_stacks() -> None:
    fake = FakeSpacelift(autodeploy=True)
    assert run(fake, grant(action="terraform.plan"))["applied"] is False
    assert fake.run_type == "PROPOSED" and fake.ops == ["runTrigger"]


def test_failed_proposed_plan_fails_the_request() -> None:
    with pytest.raises(ExecutorError, match="ended FAILED"):
        run(FakeSpacelift(failed_plan="FAILED"), grant(action="terraform.plan"))


def test_nothing_to_change_applies_nothing() -> None:
    fake = FakeSpacelift([], full=[])
    assert run(fake) == {"run": "run-1", "url": URL, "applied": False, "changes": []}
    assert fake.ops == ["runTrigger"]
    fake = FakeSpacelift([])
    assert run(fake)["changes"] == []
    assert fake.ops == ["runTrigger", "runTargetedReplan"]


def test_autodeploy_stacks_are_refused() -> None:
    fake = FakeSpacelift(autodeploy=True)
    with pytest.raises(ExecutorError, match="turn off autodeploy"):
        run(fake)
    assert fake.ops == []


def test_unconfirmable_run_is_discarded() -> None:
    fake = FakeSpacelift(can_confirm=False)
    with pytest.raises(ExecutorError, match="won't let Weirkey confirm"):
        run(fake)
    assert fake.ops[-1] == "runDiscard"


def test_failed_plan_or_apply_fails_the_request() -> None:
    with pytest.raises(ExecutorError, match="run ended FAILED"):
        run(FakeSpacelift(failed_plan="FAILED"))
    with pytest.raises(ExecutorError, match="apply ended FAILED"):
        run(FakeSpacelift(applied="FAILED"))


def test_plan_not_done_by_the_window_end_is_stopped() -> None:
    fake = FakeSpacelift(polls=10**6)
    with pytest.raises(ExecutorError, match="window ended before"):
        run(fake, grant(minutes=0))
    assert fake.ops == ["runTrigger", "runCancel"]


def test_apply_still_running_is_left_to_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spacelift, "MARGIN", timedelta(hours=1))
    fake = FakeSpacelift(apply_polls=10**6)
    out = run(fake)
    assert out["applied"] is False and out["status"] == "applying"
    assert fake.ops[-1] == "runConfirm"


def test_setup_and_access_errors_are_clear() -> None:
    ex = executor(FakeSpacelift(), secret=None)
    with pytest.raises(ExecutorError, match="WEIRKEY_SPACELIFT_API_KEY_SECRET"):
        ex.run(grant(), ex.plan(grant()))
    ex = executor(FakeSpacelift(), secret="wrong")
    with pytest.raises(ExecutorError, match="refused the API key"):
        ex.run(grant(), ex.plan(grant()))
    g = Grant(**{**grant().__dict__, "system_config": {**CONFIG, "workspace": "nope"}})
    with pytest.raises(ExecutorError, match="no Spacelift stack 'nope'"):
        run(FakeSpacelift(), g)


def test_key_is_exchanged_once_and_never_sent_again() -> None:
    fake = FakeSpacelift()
    run(fake)
    bodies = [r.content.decode() for r in fake.requests]
    assert sum("shh" in b for b in bodies) == 1


def test_window_ending_while_checking_discards_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    real = spacelift.check

    def slow_check(*args: Any) -> None:
        real(*args)
        monkeypatch.setattr(spacelift, "utcnow", lambda: utcnow() + timedelta(days=1))

    monkeypatch.setattr(spacelift, "check", slow_check)
    fake = FakeSpacelift()
    with pytest.raises(ExecutorError, match="window ended"):
        run(fake)
    assert fake.ops[-1] == "runDiscard" and "runConfirm" not in fake.ops


def test_cancel_before_confirm_discards_the_run() -> None:
    fake = FakeSpacelift()
    g = dataclasses.replace(grant(), cancelled=lambda: True)
    with pytest.raises(ExecutorError, match="cancelled before Weirkey confirmed"):
        run(fake, g)
    assert fake.ops[-1] == "runDiscard" and "runConfirm" not in fake.ops


def test_failed_cancel_check_discards_the_run() -> None:
    def broken() -> bool:
        raise RuntimeError("database unavailable")

    fake = FakeSpacelift()
    with pytest.raises(RuntimeError):
        run(fake, dataclasses.replace(grant(), cancelled=broken))
    assert fake.ops[-1] == "runDiscard" and "runConfirm" not in fake.ops


def test_window_ending_during_cancel_check_discards_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow_check() -> bool:
        later = utcnow() + timedelta(hours=1)
        monkeypatch.setattr(spacelift, "utcnow", lambda: later)
        return False

    fake = FakeSpacelift()
    with pytest.raises(ExecutorError, match="window ended before Weirkey finished"):
        run(fake, dataclasses.replace(grant(), cancelled=slow_check))
    assert fake.ops[-1] == "runDiscard" and "runConfirm" not in fake.ops


def test_refused_replan_discards_the_full_plan() -> None:
    fake = FakeSpacelift(replan_refused=True)
    with pytest.raises(ExecutorError, match="needs Business"):
        run(fake)
    assert fake.ops == ["runTrigger", "runTargetedReplan", "runDiscard"]
