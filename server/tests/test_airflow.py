import asyncio
import time
from collections.abc import Callable
from typing import Any

import pytest
from airflow.sdk import BaseHook
from fastapi.testclient import TestClient

pytest.importorskip("airflow.sdk")

from airflow.sdk.exceptions import AirflowFailException, TaskDeferred  # noqa: E402
from airflow.triggers.base import TriggerEvent  # noqa: E402

from weirkey import Client, WeirkeyError  # noqa: E402
from weirkey.airflow import (  # noqa: E402
    WeirkeyDecisionTrigger,
    WeirkeyHook,
    WeirkeyRequestOperator,
    _client,
)

from .test_cli import FixedPolicy  # noqa: E402


class TI:
    dag_id, task_id, run_id = "train", "gpus", "manual__1"


CONTEXT = {"ti": TI()}


@pytest.fixture
def people(make_actor, staging) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return {"dev": make_actor("dev"), "lead": make_actor("lead")}


@pytest.fixture
def connect(app):  # type: ignore[no-untyped-def]
    def _connect(token: str) -> Client:
        return Client(http=TestClient(app, headers={"Authorization": f"Bearer {token}"}))

    return _connect


@pytest.fixture
def dev(connect, people, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """Every hook connects to the test server as `dev`."""
    token = people["dev"]["token"]
    monkeypatch.setattr(WeirkeyHook, "get_conn", lambda self: connect(token))

    async def aget_conn(self: WeirkeyHook) -> Client:
        return connect(token)

    monkeypatch.setattr(WeirkeyHook, "aget_conn", aget_conn)
    return connect(token)


@pytest.fixture
def lead(connect, people) -> Client:  # type: ignore[no-untyped-def]
    return connect(people["lead"]["token"])


Op = Callable[..., WeirkeyRequestOperator]


@pytest.fixture
def op(staging: dict[str, Any]) -> Op:
    def _op(**kw: Any) -> WeirkeyRequestOperator:
        return WeirkeyRequestOperator(
            task_id="gpus",
            text="restart the payments pods in staging",
            system=staging["id"],
            action="kubernetes.rollout_restart",
            scope_resources=["deployment/payments"],
            **kw,
        )

    return _op


def first(trigger: WeirkeyDecisionTrigger) -> TriggerEvent:
    async def go() -> TriggerEvent:
        return await anext(trigger.run())

    return asyncio.run(go())


def deferred(task: WeirkeyRequestOperator) -> TaskDeferred:
    with pytest.raises(TaskDeferred) as exc:
        task.execute(CONTEXT)
    return exc.value


def test_a_pending_request_defers_until_approved(dev: Client, lead: Client, op: Op) -> None:
    task = op(poll_interval=0)
    defer = deferred(task)
    trigger = defer.trigger
    assert isinstance(trigger, WeirkeyDecisionTrigger)
    assert defer.method_name == "execute_complete"
    req = dev.get(trigger.request_id)
    assert req["status"] == "pending_approval"
    assert req["justification"] == "Airflow train.gpus, run manual__1"
    lead.approve(trigger.request_id)
    event = first(trigger)
    assert event.payload == {"request_id": trigger.request_id, "status": "approved"}
    out = task.execute_complete(CONTEXT, event.payload)
    assert out == {"id": trigger.request_id, "status": "approved"}


def test_the_trigger_survives_serialization(dev: Client, op: Op) -> None:
    trigger = deferred(op()).trigger
    path, kwargs = trigger.serialize()
    assert path == "weirkey.airflow.WeirkeyDecisionTrigger"
    assert WeirkeyDecisionTrigger(**kwargs).serialize() == (path, kwargs)


def test_a_denied_request_fails_the_task(dev: Client, lead: Client, op: Op) -> None:
    task = op(poll_interval=0)
    trigger = deferred(task).trigger
    lead.deny(trigger.request_id)
    event = first(trigger)
    with pytest.raises(AirflowFailException, match="is denied, not approved"):
        task.execute_complete(CONTEXT, event.payload)


def test_no_decision_in_time_cancels_the_request(dev: Client, op: Op) -> None:
    task = op(decision_timeout=0, poll_interval=0)
    trigger = deferred(task).trigger
    event = first(trigger)
    assert event.payload["status"] == "timeout"
    with pytest.raises(AirflowFailException, match="cancelled: no decision within 0s"):
        task.execute_complete(CONTEXT, event.payload)
    assert dev.get(trigger.request_id)["status"] == "cancelled"


def test_an_approval_after_the_deadline_is_cancelled(dev: Client, lead: Client, op: Op) -> None:
    task = op(decision_timeout=0, poll_interval=0)
    trigger = deferred(task).trigger
    event = first(trigger)
    assert event.payload["status"] == "timeout"
    lead.approve(trigger.request_id)
    with pytest.raises(AirflowFailException, match="cancelled: no decision within 0s"):
        task.execute_complete(CONTEXT, event.payload)
    assert dev.get(trigger.request_id)["status"] == "cancelled"


def test_an_approval_before_the_deadline_counts(
    dev: Client, lead: Client, monkeypatch: pytest.MonkeyPatch, op: Op
) -> None:
    task = op(poll_interval=0)
    trigger = deferred(task).trigger
    trigger.deadline = time.time() + 60
    reads = []
    get = Client.get

    def approve_after_first_read(self: Client, request_id: str) -> Any:
        req = get(self, request_id)
        if not reads:
            lead.approve(request_id)
            trigger.deadline = time.time()  # the deadline passes while the poll returns
        reads.append(req["status"])
        return req

    monkeypatch.setattr(Client, "get", approve_after_first_read)
    event = first(trigger)
    assert reads == ["pending_approval", "approved"]
    assert event.payload["status"] == "approved"


def test_an_approval_seen_after_the_deadline_is_a_timeout(
    dev: Client, lead: Client, op: Op
) -> None:
    task = op(poll_interval=0)
    trigger = deferred(task).trigger
    trigger.deadline = time.time() - 1
    lead.approve(trigger.request_id)
    event = first(trigger)
    assert event.payload["status"] == "timeout"
    with pytest.raises(AirflowFailException, match="cancelled"):
        task.execute_complete(CONTEXT, event.payload)
    assert dev.get(trigger.request_id)["status"] == "cancelled"


def test_killing_the_deferred_task_cancels_the_request(dev: Client, op: Op) -> None:
    trigger = deferred(op()).trigger
    asyncio.run(trigger.on_kill())
    assert dev.get(trigger.request_id)["status"] == "cancelled"


def test_killing_after_a_decision_leaves_the_request(dev: Client, lead: Client, op: Op) -> None:
    trigger = deferred(op()).trigger
    lead.approve(trigger.request_id)
    asyncio.run(trigger.on_kill())
    assert dev.get(trigger.request_id)["status"] == "approved"


def test_an_error_from_weirkey_ends_the_wait(dev: Client) -> None:
    trigger = WeirkeyDecisionTrigger("nope", "weirkey_default", 0, 0)
    event = first(trigger)
    assert event.payload["request_id"] == "nope" and "404" in event.payload["error"]


def test_explicit_scope_approved_by_policy_needs_no_wait(
    dev: Client, staging: dict[str, Any], app: Any
) -> None:
    app.state.policy = FixedPolicy("allow")
    task = WeirkeyRequestOperator(
        task_id="logs",
        system=staging["id"],
        action="kubernetes.pods.logs",
        scope_resources=["deployment/web"],
        justification="debugging",
    )
    out = task.execute(CONTEXT)
    req = dev.get(out["id"])
    assert out["status"] == "approved" == req["status"]
    assert req["scope"]["resources"] == ["deployment/web"] and req["justification"] == "debugging"


def test_without_a_triggerer_it_waits_in_the_worker(
    dev: Client, lead: Client, monkeypatch: pytest.MonkeyPatch, op: Op
) -> None:
    def approve(_: float) -> None:
        lead.approve(dev.list_requests("pending_approval")[0]["id"])

    monkeypatch.setattr("weirkey.client.time.sleep", approve)
    out = op(deferrable=False, poll_interval=0).execute(CONTEXT)
    assert out["status"] == "approved"


def test_without_a_triggerer_a_timeout_cancels(dev: Client, op: Op) -> None:
    with pytest.raises(AirflowFailException, match="cancelled"):
        op(deferrable=False, decision_timeout=0).execute(CONTEXT)
    assert dev.list_requests("cancelled")


def test_a_killed_task_cancels_its_pending_request(dev: Client, op: Op) -> None:
    task = op()
    deferred(task)
    task.on_kill()
    assert dev.get(task.request_id)["status"] == "cancelled"  # type: ignore[arg-type]


def test_execute_change_requires_completion(
    dev: Client, lead: Client, monkeypatch: pytest.MonkeyPatch, op: Op
) -> None:
    task = op(execute_change=True, poll_interval=0)
    trigger = deferred(task).trigger
    lead.approve(trigger.request_id)
    executed: list[str] = []

    def execute(self: Client, request_id: str) -> dict[str, Any]:
        executed.append(request_id)
        return {"id": request_id, "status": "failed"}

    monkeypatch.setattr(Client, "execute", execute)
    with pytest.raises(AirflowFailException, match="is failed, not completed"):
        task.execute_complete(CONTEXT, first(trigger).payload)
    assert executed == [trigger.request_id]


def test_an_unscoped_request_says_what_to_add(dev: Client) -> None:
    with pytest.raises(AirflowFailException, match="give system, action and scope_resources"):
        WeirkeyRequestOperator(task_id="x", text="do something vague", execute_change=True).execute(
            CONTEXT
        )
    assert [r["status"] for r in dev.list_requests(mine=True)] == ["cancelled"]


def test_text_alone_needs_execute_change() -> None:
    # The DAG makes the change itself, so a scope proposed from the text could approve a
    # different change than the one it makes.
    with pytest.raises(ValueError, match="without execute_change, give system, action"):
        WeirkeyRequestOperator(task_id="x", text="deploy web to production")


def test_an_approval_for_a_different_scope_fails_and_cancels(
    dev: Client, lead: Client, monkeypatch: pytest.MonkeyPatch, op: Op
) -> None:
    task = op(poll_interval=0)
    trigger = deferred(task).trigger
    lead.approve(trigger.request_id)
    event = first(trigger)
    get = Client.get

    def other_scope(self: Client, request_id: str) -> dict[str, Any]:
        req = get(self, request_id)
        return {**req, "scope": {**req["scope"], "resources": ["deployment/web"]}}

    monkeypatch.setattr(Client, "get", other_scope)
    with pytest.raises(AirflowFailException, match="approved scope differs"):
        task.execute_complete(CONTEXT, event.payload)
    assert get(dev, trigger.request_id)["status"] == "cancelled"


@pytest.mark.parametrize(
    "change",
    [
        {"system_id": "another-system"},
        {"scope": {"action": "kubernetes.scale"}},
        {"scope": {"params": {"replicas": 50}}},
    ],
)
def test_an_auto_approval_for_a_different_scope_fails_and_cancels(
    dev: Client, app: Any, monkeypatch: pytest.MonkeyPatch, op: Op, change: dict[str, Any]
) -> None:
    app.state.policy = FixedPolicy("allow")
    request = Client.request
    executed: list[str] = []

    def other_scope(self: Client, *args: Any, **kwargs: Any) -> dict[str, Any]:
        req = request(self, *args, **kwargs)
        return {**req, **change, "scope": {**req["scope"], **change.get("scope", {})}}

    monkeypatch.setattr(Client, "request", other_scope)
    monkeypatch.setattr(Client, "execute", lambda self, request_id: executed.append(request_id))
    with pytest.raises(AirflowFailException, match="approved scope differs"):
        op(execute_change=True).execute(CONTEXT)
    (req,) = dev.list_requests(mine=True)
    assert req["status"] == "cancelled" and executed == []


def test_operator_arguments_are_checked() -> None:
    with pytest.raises(ValueError, match="give text"):
        WeirkeyRequestOperator(task_id="x")
    with pytest.raises(ValueError, match="needs a system and scope_resources"):
        WeirkeyRequestOperator(task_id="x", action="kubernetes.scale")
    with pytest.raises(ValueError, match="need an explicit action"):
        WeirkeyRequestOperator(task_id="x", text="scale", scope_resources=["deployment/a"])


def test_credentials_come_from_the_hook_not_xcom(
    dev: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Client, "credentials", lambda self, rid: {"token": f"for-{rid}"})
    assert WeirkeyHook().credentials("r1") == {"token": "for-r1"}


def bearer(client: Client) -> str:
    """The Authorization header the client sends, whether set as a header or by an httpx auth."""
    request = client._http.build_request("GET", "/")
    if auth := client._http.auth:
        request = next(auth.auth_flow(request))
    return request.headers["Authorization"]


class Conn:
    def __init__(self, **kw: Any) -> None:
        self.conn_id, self.schema, self.port, self.password = "weirkey_default", None, None, "t"
        self.host = None
        self.__dict__.update(kw)


@pytest.mark.parametrize(
    ("conn", "url"),
    [
        (Conn(host="https://wk.example.com/"), "https://wk.example.com"),
        (Conn(host="wk.example.com"), "https://wk.example.com"),
        (Conn(host="localhost", schema="http", port=8000), "http://localhost:8000"),
    ],
)
def test_connection_to_client(conn: Conn, url: str) -> None:
    with _client(conn) as client:
        assert str(client._http.base_url).rstrip("/") == url
        assert bearer(client) == "Bearer t"


def test_a_plain_http_connection_is_refused() -> None:
    with pytest.raises(WeirkeyError, match="refusing to send"):
        _client(Conn(host="weirkey", schema="http", port=8000))


@pytest.mark.parametrize(
    ("conn", "match"), [(Conn(), "no host"), (Conn(host="h", password=None), "no password")]
)
def test_incomplete_connections(conn: Conn, match: str) -> None:
    with pytest.raises(Exception, match=match):
        _client(conn)


def test_the_hook_reads_an_airflow_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "AIRFLOW_CONN_WEIRKEY_TEST",
        '{"conn_type": "generic", "host": "https://wk.example.com", "password": "secret-token"}',
    )
    hook = WeirkeyHook("weirkey_test")
    with hook.get_conn() as client:
        assert str(client._http.base_url).startswith("https://wk.example.com")
    client = asyncio.run(hook.aget_conn())
    assert bearer(client) == "Bearer secret-token"
    client.close()
    # Airflow before 3.1 has no async lookup.
    monkeypatch.delattr(BaseHook, "aget_connection")
    client = asyncio.run(hook.aget_conn())
    assert bearer(client) == "Bearer secret-token"
    client.close()
