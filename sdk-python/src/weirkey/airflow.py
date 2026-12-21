"""Airflow operator that asks Weirkey for access mid-run and waits for the decision.

Works on Airflow 3 and 2.10+, so on MWAA, Cloud Composer and Astronomer too. Install
`weirkey` in the Airflow environment and add a connection (default `weirkey_default`) whose
host is the Weirkey URL and whose password is the DAG's Weirkey token:

    from weirkey.airflow import WeirkeyHook, WeirkeyRequestOperator

    gpus = WeirkeyRequestOperator(
        task_id="gpus",
        system="{{ var.value.weirkey_ml_prod_system_id }}",
        action="kubernetes.scale",
        scope_resources=["deployment/gpu-pool"],
        scope_params={"replicas": 8},
        justification="nightly training run {{ run_id }}",
    )

The task waits in the triggerer, not a worker slot, until someone approves or denies; it fails
unless the request is approved. It returns only the request's id and status, so no credential
reaches XCom; a later task collects one with `WeirkeyHook().credentials(request_id)`.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from airflow.sdk import BaseHook, BaseOperator
    from airflow.sdk.exceptions import AirflowFailException
else:
    try:
        from airflow.sdk import BaseHook, BaseOperator
        from airflow.sdk.exceptions import AirflowFailException
    except ImportError:  # Airflow 2
        from airflow.exceptions import AirflowFailException
        from airflow.hooks.base import BaseHook
        from airflow.models import BaseOperator
from airflow.triggers.base import BaseTrigger, TriggerEvent

from weirkey.client import WAITING, Client, Request, WeirkeyError, scope, scope_differs

__all__ = ["WeirkeyDecisionTrigger", "WeirkeyHook", "WeirkeyRequestOperator"]


def _client(conn: Any) -> Client:
    host = (conn.host or "").rstrip("/")
    if not host:
        raise WeirkeyError(f"Airflow connection {conn.conn_id} has no host; set the Weirkey URL")
    if "://" not in host:
        host = f"{conn.schema or 'https'}://{host}" + (f":{conn.port}" if conn.port else "")
    if not conn.password:
        raise WeirkeyError(f"Airflow connection {conn.conn_id} has no password; set the token")
    return Client(host, conn.password)


class WeirkeyHook(BaseHook):
    """A Weirkey client from an Airflow connection: host is the URL, password the token."""

    conn_name_attr = "weirkey_conn_id"
    default_conn_name = "weirkey_default"
    conn_type = "generic"
    hook_name = "Weirkey"

    def __init__(self, weirkey_conn_id: str = default_conn_name) -> None:
        super().__init__()
        self.weirkey_conn_id = weirkey_conn_id

    def get_conn(self) -> Client:
        return _client(self.get_connection(self.weirkey_conn_id))

    async def aget_conn(self) -> Client:
        # Airflow 3's triggerer must not look a connection up synchronously.
        lookup = getattr(BaseHook, "aget_connection", None)
        if lookup is not None:
            return _client(await lookup(self.weirkey_conn_id))
        # Airflow 3.0's supervisor bridge only answers asgiref's thread, not asyncio.to_thread's.
        from asgiref.sync import sync_to_async

        return _client(await sync_to_async(self.get_connection)(self.weirkey_conn_id))

    def credentials(self, request_id: str) -> dict[str, Any]:
        """Collect the approved request's short-lived credential. Works only once."""
        with self.get_conn() as client:
            return client.credentials(request_id)


class WeirkeyDecisionTrigger(BaseTrigger):
    """Polls a request until it is decided or `deadline` (epoch seconds) passes."""

    def __init__(
        self, request_id: str, weirkey_conn_id: str, deadline: float, poll_interval: float
    ) -> None:
        super().__init__()  # type: ignore[no-untyped-call]
        self.request_id = request_id
        self.weirkey_conn_id = weirkey_conn_id
        self.deadline = deadline
        self.poll_interval = poll_interval

    def serialize(self) -> tuple[str, dict[str, Any]]:
        return (
            f"{type(self).__module__}.{type(self).__qualname__}",
            {
                "request_id": self.request_id,
                "weirkey_conn_id": self.weirkey_conn_id,
                "deadline": self.deadline,
                "poll_interval": self.poll_interval,
            },
        )

    async def run(self) -> AsyncIterator[TriggerEvent]:
        event = {"request_id": self.request_id}
        try:
            client = await WeirkeyHook(self.weirkey_conn_id).aget_conn()
        except Exception as exc:
            yield _event({**event, "error": str(exc)})
            return
        try:
            while True:
                # Read once more at the deadline, so a timeout means it was still undecided then.
                expired = time.time() >= self.deadline
                try:
                    req = await asyncio.to_thread(client.get, self.request_id)
                except WeirkeyError as exc:
                    if exc.status_code is not None and exc.status_code < 500:
                        yield _event({**event, "error": str(exc)})
                        return
                    self.log.warning("Weirkey unreachable, retrying: %s", exc)
                else:
                    if expired and _approved_late(req, self.deadline):
                        yield _event({**event, "status": "timeout"})
                        return
                    if req["status"] not in WAITING:
                        yield _event({**event, "status": req["status"]})
                        return
                if expired:
                    yield _event({**event, "status": "timeout"})
                    return
                left = self.deadline - time.time()
                await asyncio.sleep(max(0.0, min(self.poll_interval, left)))
        finally:
            client.close()

    async def on_kill(self) -> None:
        # Airflow calls this when someone clears or marks the deferred task, not on a move
        # to another triggerer; the operator's on_kill doesn't run while it is deferred.
        try:
            client = await WeirkeyHook(self.weirkey_conn_id).aget_conn()
            try:
                req = await asyncio.to_thread(client.get, self.request_id)
                if req["status"] in WAITING:
                    await asyncio.to_thread(_cancel, client, self.request_id, self.log)
            finally:
                client.close()
        except Exception as exc:
            self.log.warning("couldn't cancel Weirkey request %s: %s", self.request_id, exc)


class WeirkeyRequestOperator(BaseOperator):
    """Request access from Weirkey and wait; succeed only if the request is approved.

    Give the scope of the change the DAG makes with `system`, `action` and `scope_resources`;
    the task fails if the approved scope differs. With `execute_change`, Weirkey also makes the
    approved change and the task succeeds only once it completes; only then may `text` alone
    ask in plain language and let Weirkey propose the scope. A request still undecided after
    `decision_timeout` seconds, or whose task is killed while waiting, is cancelled.
    """

    template_fields: Sequence[str] = (
        "text",
        "system",
        "action",
        "scope_resources",
        "scope_params",
        "justification",
    )

    def __init__(
        self,
        *,
        text: str | None = None,
        system: str | None = None,
        action: str | None = None,
        scope_resources: list[str] | None = None,
        duration_seconds: int = 3600,
        scope_params: dict[str, Any] | None = None,
        justification: str | None = None,
        execute_change: bool = False,
        decision_timeout: float = 3600,
        poll_interval: float = 30,
        deferrable: bool = True,
        weirkey_conn_id: str = WeirkeyHook.default_conn_name,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if not (text or action):
            raise ValueError("give text, or an action with system and scope_resources")
        if action and not (system and scope_resources):
            raise ValueError("an explicit action needs a system and scope_resources")
        if not action and (scope_resources or scope_params):
            raise ValueError("scope_resources and scope_params need an explicit action")
        if not action and not execute_change:
            # The DAG makes the change itself, so the approval must name that change: a scope
            # proposed from the text could be a different one that policy allows.
            raise ValueError("without execute_change, give system, action and scope_resources")
        self.text = text
        self.system = system
        self.action = action
        self.scope_resources = scope_resources
        self.duration_seconds = duration_seconds
        self.scope_params = scope_params
        self.justification = justification
        self.execute_change = execute_change
        self.decision_timeout = decision_timeout
        self.poll_interval = poll_interval
        self.deferrable = deferrable
        self.weirkey_conn_id = weirkey_conn_id
        self.request_id: str | None = None

    def _hook(self) -> WeirkeyHook:
        return WeirkeyHook(self.weirkey_conn_id)

    def _explicit_scope(self) -> dict[str, Any] | None:
        if not self.action:
            return None
        resources = list(self.scope_resources or [])
        return scope(self.action, resources, self.duration_seconds, self.scope_params)

    def execute(self, context: Any) -> dict[str, str]:
        with self._hook().get_conn() as client:
            req = client.request(
                self.text,
                system=self.system,
                scope=self._explicit_scope(),
                justification=self.justification or _justification(context),
            )
            self.request_id = req["id"]
            self.log.info("Weirkey request %s is %s", req["id"], req["status"])
            if req["status"] in WAITING:
                if self.deferrable:
                    self.defer(
                        trigger=WeirkeyDecisionTrigger(
                            req["id"],
                            self.weirkey_conn_id,
                            time.time() + self.decision_timeout,
                            self.poll_interval,
                        ),
                        method_name="execute_complete",
                    )
                req = self._wait(client, req)
            return self._finish(client, req)

    def execute_complete(self, context: Any, event: dict[str, Any]) -> dict[str, str]:
        request_id = event["request_id"]
        with self._hook().get_conn() as client:
            req = client.get(request_id)
            # An approval that lands after the deadline doesn't count.
            late = event.get("status") == "timeout" and req["status"] == "approved"
            if req["status"] in WAITING or late:
                _cancel(client, request_id, self.log)
                why = event.get("error") or f"no decision within {self.decision_timeout:g}s"
                raise AirflowFailException(f"Weirkey request {request_id} cancelled: {why}")
            return self._finish(client, req)

    def _wait(self, client: Client, req: Request) -> Request:
        try:
            return client.wait(
                req["id"], timeout=self.decision_timeout, poll_interval=self.poll_interval
            )
        except TimeoutError:
            _cancel(client, req["id"], self.log)
            raise AirflowFailException(
                f"Weirkey request {req['id']} cancelled: no decision within "
                f"{self.decision_timeout:g}s"
            ) from None
        except WeirkeyError:
            # A retry submits a new request; don't leave this one to be approved later.
            _cancel(client, req["id"], self.log)
            raise

    def _finish(self, client: Client, req: Request) -> dict[str, str]:
        explicit = self._explicit_scope()
        if req["status"] == "approved" and explicit and scope_differs(req, self.system, explicit):
            _cancel(client, req["id"], self.log)
            raise AirflowFailException(
                f"Weirkey request {req['id']} cancelled: the approved scope differs from the one "
                "asked for"
            )
        if req["status"] == "approved" and self.execute_change:
            req = client.execute(req["id"])
        want = "completed" if self.execute_change else "approved"
        if req["status"] != want:
            if req["status"] == "submitted":
                # A rerun submits a new request; don't leave this one open.
                _cancel(client, req["id"], self.log)
            hint = " (no scope could be proposed; give system, action and scope_resources)"
            raise AirflowFailException(
                f"Weirkey request {req['id']} is {req['status']}, not {want}"
                + (hint if req["status"] == "submitted" else "")
            )
        return {"id": req["id"], "status": req["status"]}

    def on_kill(self) -> None:
        if self.request_id is None:
            return
        try:
            with self._hook().get_conn() as client:
                if client.get(self.request_id)["status"] in WAITING:
                    _cancel(client, self.request_id, self.log)
        except WeirkeyError as exc:
            self.log.warning("couldn't cancel Weirkey request %s: %s", self.request_id, exc)


def _event(payload: dict[str, Any]) -> TriggerEvent:
    return TriggerEvent(payload)  # type: ignore[no-untyped-call]


def _approved_late(req: Request, deadline: float) -> bool:
    # The request is updated when it is approved, so updated_at is the approval time.
    approved_at = datetime.fromisoformat(req["updated_at"].replace("Z", "+00:00"))
    return req["status"] == "approved" and approved_at.timestamp() > deadline


def _cancel(client: Client, request_id: str, log: Any) -> None:
    try:
        client.cancel(request_id)
    except WeirkeyError as exc:
        log.warning("couldn't cancel Weirkey request %s: %s", request_id, exc)


def _justification(context: Any) -> str:
    ti = context.get("ti") or context.get("task_instance")
    if ti is None:
        return "Airflow task"
    return f"Airflow {ti.dag_id}.{ti.task_id}, run {ti.run_id}"
