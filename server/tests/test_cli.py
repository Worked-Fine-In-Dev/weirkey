import json
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tests.conftest import ADMIN_TOKEN
from weirkey import Client, cli

runner = CliRunner()
Run = Callable[..., Any]


@pytest.fixture
def run(app, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Iterator[Run]:  # type: ignore[no-untyped-def]
    def _run(*args: str, token: str = ADMIN_TOKEN, ok: bool = True) -> Any:
        api = TestClient(app, headers={"Authorization": f"Bearer {token}"})
        monkeypatch.setattr(cli, "make_client", lambda: Client(http=api))
        result = runner.invoke(cli.app, list(args))
        assert (result.exit_code == 0) == ok, result.output
        return result

    yield _run


def _json(result: Any) -> Any:
    return json.loads(result.stdout)


@pytest.fixture
def people(run: Run) -> dict[str, dict[str, Any]]:
    run("systems", "add", "staging-cluster", "--kind", "kubernetes", "--environment", "staging")
    dev = _json(run("actors", "add", "dev", "--json"))
    ops = _json(run("actors", "add", "ops", "--admin", "--json"))
    lead = _json(
        run(
            "actors",
            "add",
            "lead",
            "--approver",
            "--external-id",
            "slack:ULEAD",
            "--json",
            token=ops["token"],
        )
    )
    return {"dev": dev, "lead": lead}


def test_whoami(run: Run) -> None:
    assert "admin (human, admin)" in run("whoami").stdout


def test_ask_text_gets_ai_scope(run: Run, people: dict[str, Any]) -> None:
    out = run("ask", "restart the payments pods in staging", token=people["dev"]["token"]).stdout
    assert "pending_approval" in out
    assert "kubernetes.rollout_restart on deployment/payments" in out
    assert "proposed: by builtin.rules" in out


def test_ask_with_explicit_scope_and_params(run: Run, people: dict[str, Any]) -> None:
    (system,) = _json(run("systems", "list", "--json"))
    req = _json(
        run(
            "ask", "scale checkout", "--system", system["id"], "--action", "kubernetes.scale",
            "--resource", "deployment/checkout", "--duration", "600",
            "--param", "replicas=3", "--param", "namespace=shop", "--json",
            token=people["dev"]["token"],
        )
    )  # fmt: skip
    assert req["scope"]["params"] == {"replicas": 3, "namespace": "shop"}
    assert req["scope"]["duration_seconds"] == 600


def test_ask_action_needs_system_and_resource(run: Run) -> None:
    out = run("ask", "x", "--action", "kubernetes.scale", ok=False).output
    assert "--action needs --system" in out


@pytest.mark.parametrize(
    "extra", [["--resource", "deployment/x"], ["--duration", "60"], ["--param", "a=1"]]
)
def test_ask_scope_options_need_action(run: Run, extra: list[str]) -> None:
    out = run("ask", "restart x in staging", *extra, ok=False).output
    assert "need --action" in out


def test_ask_passes_zero_duration_through(run: Run, people: dict[str, Any]) -> None:
    (system,) = _json(run("systems", "list", "--json"))
    out = run(
        "ask", "x", "--system", system["id"], "--action", "a.b", "--resource", "r",
        "--duration", "0", token=people["dev"]["token"], ok=False,
    ).output  # fmt: skip
    assert "422" in out


def test_bad_param(run: Run, people: dict[str, Any]) -> None:
    (system,) = _json(run("systems", "list", "--json"))
    out = run(
        "ask", "x", "--system", system["id"], "--action", "a.b", "--resource", "r",
        "--param", "oops", ok=False,
    ).output  # fmt: skip
    assert "key=value" in out


def test_show_escapes_terminal_controls(run: Run, people: dict[str, Any]) -> None:
    text = "fix it\x1b[2K\r  action:   harmless\nreally"
    req = _json(run("ask", text, "--json", token=people["dev"]["token"]))
    for out in (run("show", req["id"]).stdout, run("list").stdout):
        assert "\x1b" not in out and "\\x1b[2K\\r" in out
    assert "harmless\\nreally" in run("show", req["id"]).stdout


def test_scope_then_approve_flow(run: Run, people: dict[str, Any]) -> None:
    dev, lead = people["dev"]["token"], people["lead"]["token"]
    req = _json(run("ask", "something unclear", "--json", token=dev))
    assert req["status"] == "submitted"
    (system,) = _json(run("systems", "list", "--json"))
    run(
        "scope", req["id"], "--system", system["id"], "--action", "kubernetes.rollout_restart",
        "--resource", "deployment/payments", token=dev,
    )  # fmt: skip
    assert req["id"] in run("list", "--status", "pending_approval").stdout

    own = run("approve", req["id"], token=dev, ok=False)
    assert "403: segregation of duties" in own.output
    out = run("approve", req["id"], "--comment", "go", token=lead).stdout
    assert "approved" in out and "go" in out and "expires:" in out
    assert "approved" in run("show", req["id"]).stdout

    events = run("evidence", "--request", req["id"]).stdout
    assert "approval.recorded" in events and "ai.unscoped" in events
    assert "valid:" in run("verify").stdout


def test_deny_and_cancel(run: Run, people: dict[str, Any]) -> None:
    dev, lead = people["dev"]["token"], people["lead"]["token"]
    first = _json(run("ask", "restart payments in staging", "--json", token=dev))
    assert _json(run("deny", first["id"], "--json", token=lead))["status"] == "denied"
    second = _json(run("ask", "restart payments in staging", "--json", token=dev))
    assert _json(run("cancel", second["id"], "--json", token=dev))["status"] == "cancelled"


def test_actors_list_shows_external_id(run: Run, people: dict[str, Any]) -> None:
    assert "slack:ULEAD" in run("actors", "list").stdout


def test_missing_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEIRKEY_TOKEN", raising=False)
    result = runner.invoke(cli.app, ["whoami"])
    assert result.exit_code == 1 and "WEIRKEY_TOKEN" in result.output


def test_unreachable_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEIRKEY_TOKEN", "wk_x")
    monkeypatch.setenv("WEIRKEY_API_URL", "http://127.0.0.1:9")
    result = runner.invoke(cli.app, ["whoami"])
    assert result.exit_code == 1 and "could not reach Weirkey" in result.output


@pytest.mark.parametrize("args", [["verify"], ["verify", "--json"]])
def test_verify_fails_on_broken_chain(monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    broken = {"valid": False, "events_checked": 3, "first_invalid_seq": 2, "error": "bad hash"}
    monkeypatch.setattr(cli, "_api", lambda call: broken)
    assert runner.invoke(cli.app, args).exit_code == 1


def test_evidence_pages(run: Run, people: dict[str, Any]) -> None:
    first = _json(run("evidence", "--limit", "2", "--json"))
    after = str(first[-1]["seq"])
    second = _json(run("evidence", "--after-seq", after, "--limit", "2", "--json"))
    assert len(first) == 2 and second and second[0]["seq"] > first[-1]["seq"]


def test_credentials_writes_a_private_kubeconfig(
    run: Run,
    people: dict[str, Any],
    app,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    from tests.test_execution import SECRET, FakeExecutor

    app.state.executors = {"kubernetes": FakeExecutor()}
    (system,) = _json(run("systems", "list", "--json"))
    dev, lead = people["dev"]["token"], people["lead"]["token"]
    req = _json(
        run(
            "ask",
            "restart payments",
            "--system",
            system["id"],
            "--action",
            "kubernetes.rollout_restart",
            "--resource",
            "deployment/payments",
            "--json",
            token=dev,
        )
    )
    run("approve", req["id"], token=lead)
    missing = tmp_path / "missing" / "cfg"
    assert (
        "cannot write"
        in run("credentials", req["id"], "-o", str(missing), token=dev, ok=False).output
    )
    assert "approved" in run("show", req["id"], token=dev).stdout
    monkeypatch.chdir(tmp_path)
    path = tmp_path / f"weirkey-{req['id'][:8]}.kubeconfig"
    path.write_text("an older and much longer kubeconfig " * 10)
    path.chmod(0o644)
    out = run("credentials", req["id"], token=dev).stdout
    assert f"export KUBECONFIG={path.name}" in out
    assert "can read: pod/payments-1" in out
    assert "kubectl logs pod/payments-1" in out
    assert path.read_text() == SECRET
    assert path.stat().st_mode & 0o777 == 0o600
    assert "executing" in run("show", req["id"], token=dev).stdout
    assert "409" in run("credentials", req["id"], token=dev, ok=False).output
    assert path.read_text() == SECRET
    fresh = tmp_path / "fresh.kubeconfig"
    run("credentials", req["id"], "-o", str(fresh), token=dev, ok=False)
    assert not fresh.exists()


def test_credentials_into_a_directory(
    run: Run,
    people: dict[str, Any],
    app,
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    from tests.test_execution import SECRET, FakeExecutor

    app.state.executors = {"kubernetes": FakeExecutor()}
    (system,) = _json(run("systems", "list", "--json"))
    dev, lead = people["dev"]["token"], people["lead"]["token"]
    req = _json(
        run(
            "ask",
            "restart payments",
            "--system",
            system["id"],
            "--action",
            "kubernetes.rollout_restart",
            "--resource",
            "deployment/payments",
            "--json",
            token=dev,
        )
    )
    run("approve", req["id"], token=lead)
    run("credentials", req["id"], "-o", str(tmp_path), token=dev)
    assert (tmp_path / f"weirkey-{req['id'][:8]}.kubeconfig").read_text() == SECRET


def test_credentials_replace_a_symlink_instead_of_following_it(
    run: Run,
    people: dict[str, Any],
    app,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    from tests.test_execution import SECRET, FakeExecutor

    app.state.executors = {"kubernetes": FakeExecutor()}
    (system,) = _json(run("systems", "list", "--json"))
    dev, lead = people["dev"]["token"], people["lead"]["token"]
    req = _json(
        run(
            "ask",
            "restart payments",
            "--system",
            system["id"],
            "--action",
            "kubernetes.rollout_restart",
            "--resource",
            "deployment/payments",
            "--json",
            token=dev,
        )
    )
    run("approve", req["id"], token=lead)
    victim = tmp_path / "victim"
    victim.write_text("keep me")
    monkeypatch.chdir(tmp_path)
    path = tmp_path / f"weirkey-{req['id'][:8]}.kubeconfig"
    path.symlink_to(victim)
    run("credentials", req["id"], token=dev)
    assert victim.read_text() == "keep me"
    assert not path.is_symlink() and path.read_text() == SECRET
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(tmp_path.glob(".*.tmp"))


def test_execute_runs_the_approved_change(run: Run, people: dict[str, Any], app) -> None:  # type: ignore[no-untyped-def]
    from tests.test_execution import FakeExecutor

    app.state.executors = {"kubernetes": FakeExecutor()}
    (system,) = _json(run("systems", "list", "--json"))
    dev, lead = people["dev"]["token"], people["lead"]["token"]
    req = _json(
        run(
            "ask", "scale payments to 3", "--system", system["id"], "--action",
            "kubernetes.scale", "--resource", "deployment/payments", "--param", "replicas=3",
            "--json", token=dev,
        )
    )  # fmt: skip
    run("approve", req["id"], token=lead)
    out = run("execute", req["id"], token=dev).stdout
    assert "completed" in out
    assert "/payments: {'replicas': 3}" in out
    assert "409" in run("execute", req["id"], token=dev, ok=False).output


def test_systems_add_with_config(run: Run) -> None:
    sid = run("systems", "add", "kind", "--kind", "kubernetes", "--environment", "staging",
              "--config", '{"context": "kind-weirkey"}').stdout.strip()  # fmt: skip
    (system,) = (s for s in _json(run("systems", "list", "--json")) if s["id"] == sid)
    assert system["config"] == {"context": "kind-weirkey"}
    for bad in ("{nope", "[1]"):
        out = run(
            "systems", "add", "x", "--kind", "k", "--environment", "e", "--config", bad, ok=False
        )
        assert "--config" in out.output


def test_actor_update_revoke_and_rotate(run: Run, people: dict[str, Any]) -> None:
    dev = people["dev"]
    out = run("actors", "update", dev["id"], "--external-id", "slack:UDEV", "--approver", "--json")
    assert _json(out)["external_id"] == "slack:UDEV" and _json(out)["is_approver"] is True

    new = run("token", "rotate", token=dev["token"]).stdout.strip()
    run("whoami", token=dev["token"], ok=False)
    assert "dev" in run("whoami", token=new).stdout

    assert "revoked 1 token(s)" in run("actors", "revoke-tokens", dev["id"]).stdout
    run("whoami", token=new, ok=False)

    issued = run("actors", "issue-token", dev["id"], "--expires-in-days", "7").stdout.strip()
    assert "dev" in run("whoami", token=issued).stdout
    assert any(t["last_used_at"] for t in _json(run("token", "list", "--json", token=issued)))
    assert "last used" in run("actors", "tokens", dev["id"]).stdout
    assert "(disabled)" in run("actors", "update", dev["id"], "--disable").stdout


def test_cannot_link_an_identity_twice(run: Run, people: dict[str, Any]) -> None:
    run("actors", "update", people["dev"]["id"], "--external-id", "slack:ULEAD", ok=False)


class FixedPolicy:
    def __init__(self, outcome: str) -> None:
        self.outcome = outcome

    def evaluate(self, policy_input: dict[str, Any]) -> Any:
        from weirkey_server.models import DecisionOutcome
        from weirkey_server.policy import PolicyResult

        return PolicyResult(DecisionOutcome(self.outcome), ["fixed"], "test.fixed", "1")


def _gate_args(system_id: str, *extra: str) -> list[str]:
    return [
        "gate", "deploy web", "--system", system_id, "--action", "github.deploy",
        "--resource", "repo/web", "--json", *extra,
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("outcome", "status", "ok"), [("allow", "approved", True), ("deny", "denied", False)]
)
def test_gate_passes_only_when_approved(
    run: Run,
    people: dict[str, Any],
    app,
    outcome: str,
    status: str,
    ok: bool,  # type: ignore[no-untyped-def]
) -> None:
    app.state.policy = FixedPolicy(outcome)
    (system,) = _json(run("systems", "list", "--json"))
    result = run(*_gate_args(system["id"]), token=people["dev"]["token"], ok=ok)
    assert _json(result)["status"] == status


def test_gate_waits_for_a_human(
    run: Run,
    people: dict[str, Any],
    app,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    lead = TestClient(app, headers={"Authorization": f"Bearer {people['lead']['token']}"})

    def approve_while_waiting(seconds: float) -> None:
        (pending,) = lead.get("/v1/requests", params={"status": "pending_approval"}).json()
        lead.post(f"/v1/requests/{pending['id']}/approvals", json={"verdict": "approve"})

    monkeypatch.setattr("weirkey.client.time.sleep", approve_while_waiting)
    (system,) = _json(run("systems", "list", "--json"))
    req = _json(run(*_gate_args(system["id"]), token=people["dev"]["token"]))
    assert req["status"] == "approved" and req["approvals"][0]["verdict"] == "approve"


def test_gate_cancels_on_timeout(run: Run, people: dict[str, Any]) -> None:
    (system,) = _json(run("systems", "list", "--json"))
    result = run(
        *_gate_args(system["id"], "--timeout", "0"), token=people["dev"]["token"], ok=False
    )
    assert "no decision within 0 s" in result.stderr
    assert _json(result)["status"] == "cancelled"


def test_gate_cancels_when_interrupted(
    run: Run, people: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("weirkey.client.time.sleep", interrupt)
    (system,) = _json(run("systems", "list", "--json"))
    result = run(*_gate_args(system["id"]), token=people["dev"]["token"], ok=False)
    assert result.exit_code == 130 and "interrupted; cancelled request" in result.stderr
    (req,) = _json(run("list", "--json"))
    assert req["status"] == "cancelled"


def test_gate_without_a_scope_needs_execute(run: Run, people: dict[str, Any], app) -> None:  # type: ignore[no-untyped-def]
    # The pipeline makes the change itself, so a proposed scope (here a read-only staging one
    # that policy allows) must not pass a gate meant for a different change.
    app.state.policy = FixedPolicy("allow")
    text = "Deploy web show me the logs of the payments pods in staging to production"
    result = run("gate", text, "--json", token=people["dev"]["token"], ok=False)
    assert "gate needs --system, --action and --resource" in result.stderr
    assert _json(run("list", "--json")) == []


def test_gate_fails_when_the_approved_scope_differs(
    run: Run,
    people: dict[str, Any],
    app,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    app.state.policy = FixedPolicy("allow")
    wait = Client.wait

    def other_scope(self: Client, *args: Any, **kwargs: Any) -> Any:
        req = wait(self, *args, **kwargs)
        return {**req, "scope": {**req["scope"], "resources": ["repo/docs"]}}

    monkeypatch.setattr(Client, "wait", other_scope)
    (system,) = _json(run("systems", "list", "--json"))
    result = run(*_gate_args(system["id"]), token=people["dev"]["token"], ok=False)
    assert "approved scope differs from the one asked for" in result.stderr
    (req,) = _json(run("list", "--json"))
    assert req["status"] == "cancelled"


def test_gate_execute_may_let_weirkey_propose_the_scope(  # type: ignore[no-untyped-def]
    run: Run, people: dict[str, Any], app
) -> None:
    from tests.test_execution import FakeExecutor

    app.state.policy = FixedPolicy("allow")
    app.state.executors = {"kubernetes": FakeExecutor()}
    req = _json(
        run(
            "gate", "scale payments in staging to 3", "--execute", "--json",
            token=people["dev"]["token"],
        )
    )  # fmt: skip
    assert req["status"] == "completed"
    assert req["scope"]["action"] == "kubernetes.scale"


def test_gate_cancels_an_unscoped_request(run: Run, people: dict[str, Any]) -> None:
    result = run("gate", "something unclear", "--execute", token=people["dev"]["token"], ok=False)
    assert "could not scope request" in result.stderr
    (req,) = _json(run("list", "--json"))
    assert req["status"] == "cancelled"


def test_gate_execute_passes_once_the_change_is_made(run: Run, people: dict[str, Any], app) -> None:  # type: ignore[no-untyped-def]
    from tests.test_execution import FakeExecutor

    app.state.policy = FixedPolicy("allow")
    app.state.executors = {"kubernetes": FakeExecutor()}
    (system,) = _json(run("systems", "list", "--json"))
    req = _json(
        run(
            "gate", "scale payments", "--system", system["id"], "--action", "kubernetes.scale",
            "--resource", "deployment/payments", "--param", "replicas=3", "--execute", "--json",
            token=people["dev"]["token"],
        )
    )  # fmt: skip
    assert req["status"] == "completed"


def test_gate_cancels_when_interrupted_while_submitting(
    run: Run, people: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal

    from weirkey.client import Client

    submit = Client.request

    def cancel_job_mid_submit(self: Client, *args: Any, **kwargs: Any) -> Any:
        os.kill(os.getpid(), signal.SIGTERM)
        return submit(self, *args, **kwargs)

    monkeypatch.setattr(Client, "request", cancel_job_mid_submit)
    (system,) = _json(run("systems", "list", "--json"))
    result = run(*_gate_args(system["id"]), token=people["dev"]["token"], ok=False)
    assert result.exit_code == 130 and "interrupted; cancelled request" in result.stderr
    (req,) = _json(run("list", "--json"))
    assert req["status"] == "cancelled"
