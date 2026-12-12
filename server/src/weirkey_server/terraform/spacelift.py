"""Spacelift, through its GraphQL API.

Spacelift has no targeted run, so for an apply or destroy Weirkey starts a tracked run and, once
it waits for confirmation, replans it with only the approved addresses (a targeted replan,
available on Spacelift's Business plan and above). Each system's `workspace` is a stack ID. The
stack must not autodeploy, or Spacelift would apply the full plan before Weirkey could check it.
`terraform.plan` uses a proposed run instead: it can never be applied and never triggers
dependent stacks, but it plans the whole stack.
"""

import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import httpx

from weirkey_server.errors import ExecutorError
from weirkey_server.execution import RUN_GRACE, Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import check, in_scope

TIMEOUT = 30.0
POLL_SECONDS = 5.0
MARGIN = timedelta(seconds=30)
FAILED = {"FAILED", "CANCELED", "DISCARDED", "STOPPED", "SKIPPED"}
NOT_STARTED = {"QUEUED", "READY", "PENDING"}
# Spacelift's change types, as the actions `terraform show -json` uses. Any other type (imports,
# forgets, moves) becomes an action no check allows, so the run is discarded.
CHANGE_ACTIONS = {
    "ADD": ["create"],
    "CHANGE": ["update"],
    "DELETE": ["delete"],
    "REPLACE_CREATE_BEFORE_DESTROY": ["create", "delete"],
    "REPLACE_DESTROY_BEFORE_CREATE": ["delete", "create"],
    "NOOP": [],
    "READ": [],
}
RUN = "id state canConfirm history { state }"


class Spacelift:
    name = "spacelift"

    def __init__(
        self,
        endpoint: str | None,
        key_id: str | None,
        key_secret: str | None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._endpoint = (endpoint or "").rstrip("/")
        self._key = (key_id, key_secret)
        self._transport = transport
        self._sleep = sleep

    def describe(self, grant: Grant) -> dict[str, Any]:
        return {}

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        key_id, key_secret = self._key
        if not (self._endpoint and key_id and key_secret):
            raise ExecutorError(
                "Spacelift is not set up here; set WEIRKEY_SPACELIFT_ENDPOINT, "
                "WEIRKEY_SPACELIFT_API_KEY_ID and WEIRKEY_SPACELIFT_API_KEY_SECRET"
            )
        with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
            api = _Api(http, f"{self._endpoint}/graphql", key_id, key_secret)
            try:
                return _Run(api, self._endpoint, grant, plan, self._sleep).carry_out()
            except httpx.HTTPError as exc:
                raise ExecutorError(f"Spacelift request failed: {exc}") from exc


class _Api:
    def __init__(self, http: httpx.Client, url: str, key_id: str, key_secret: str) -> None:
        self._http, self._url, self._key_id, self._key_secret = http, url, key_id, key_secret
        self._jwt = ""
        self._valid_until = 0.0

    def __call__(self, query: str, **variables: Any) -> dict[str, Any]:
        if time.time() > self._valid_until - 60:
            user = self._post(
                "mutation($id: ID!, $secret: String!) "
                "{ apiKeyUser(id: $id, secret: $secret) { jwt validUntil } }",
                {"id": self._key_id, "secret": self._key_secret},
                None,
            )["apiKeyUser"]
            if not user:
                raise ExecutorError("Spacelift refused the API key")
            self._jwt, self._valid_until = user["jwt"], float(user["validUntil"])
        return self._post(query, variables, self._jwt)

    def _post(self, query: str, variables: dict[str, Any], jwt: str | None) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {jwt}"} if jwt else {}
        resp = self._http.post(
            self._url, json={"query": query, "variables": variables}, headers=headers
        )
        if resp.status_code >= 400:
            raise ExecutorError(f"Spacelift API: {resp.status_code} {resp.text[:500]}")
        body = resp.json()
        if body.get("errors"):
            detail = "; ".join(e.get("message", "") for e in body["errors"])
            raise ExecutorError(f"Spacelift API: {detail}")
        data: dict[str, Any] = body["data"]
        return data


class _Run:
    def __init__(
        self,
        api: _Api,
        endpoint: str,
        grant: Grant,
        plan: dict[str, Any],
        sleep: Callable[[float], None],
    ) -> None:
        self._api, self._grant, self._plan, self._sleep = api, grant, plan, sleep
        self._stack = plan["workspace"]
        self._web = f"{endpoint}/stack/{quote(self._stack, safe='')}/run/"

    def carry_out(self) -> dict[str, Any]:
        plan, grant, stack = self._plan, self._grant, self._stack
        found = self._api("query($stack: ID!) { stack(id: $stack) { autodeploy } }", stack=stack)
        if not found["stack"]:
            raise ExecutorError(f"no Spacelift stack {stack!r}, or the API key can't see it")
        if plan["action"] == "terraform.plan":
            return self._proposed()
        if found["stack"]["autodeploy"]:
            raise ExecutorError(
                f"Spacelift stack {stack!r} applies plans automatically; turn off autodeploy "
                "so Weirkey can check the plan before it is applied"
            )
        rid = self._trigger("TRACKED")
        result: dict[str, Any] = {"run": rid, "url": self._web + rid, "applied": False}

        # The approval allows starting a change only within the window.
        run = self._planned(rid, result, plans=1)
        if run["state"] == "FINISHED":
            return {**result, "changes": []}  # the stack has nothing to change
        replan = (
            "mutation($stack: ID!, $run: ID!, $targets: [String!]!) "
            f"{{ runTargetedReplan(stack: $stack, run: $run, targets: $targets) {{ {RUN} }} }}"
        )
        try:
            self._api(replan, stack=stack, run=rid, targets=plan["targets"])
        except (ExecutorError, httpx.HTTPError):
            # The full plan would otherwise wait for confirmation and block the stack.
            self._discard(rid)
            raise
        run = self._planned(rid, result, plans=_plans(run) + 1)
        if run["state"] == "FINISHED":
            return {**result, "changes": []}
        try:
            result["changes"] = changes = self._changes(rid)
            check(changes, plan["targets"], plan["action"])
            if grant.cancelled():
                raise ExecutorError(
                    "the request was cancelled before Weirkey confirmed the run; Weirkey "
                    f"discarded it and nothing was applied ({result['url']})"
                )
            # Checked last: the cancel check reads the database and can outlast the window.
            if plan["action"] != "terraform.plan" and utcnow() >= grant.expires_at:
                raise ExecutorError(
                    "the window ended before Weirkey finished checking the plan; nothing was "
                    f"applied ({result['url']})"
                )
        except Exception:
            # An unconfirmed run blocks every later run on the stack.
            self._discard(rid)
            raise
        if not run["canConfirm"]:
            self._discard(rid)
            raise ExecutorError(
                "Spacelift won't let Weirkey confirm the run (an approval policy may need "
                f"more reviews); Weirkey discarded it and nothing was applied ({result['url']})"
            )
        self._mutate("runConfirm", rid)

        # From here the apply is the runner's; Weirkey reports it but never stops it.
        left = grant.expires_at + RUN_GRACE - MARGIN - utcnow()
        done = self._until(rid, lambda r: r["state"] in FAILED | {"FINISHED"}, left)
        if done is None:
            return {**result, "status": "applying"}
        if done["state"] != "FINISHED":
            raise ExecutorError(f"the Spacelift apply ended {done['state']} ({result['url']})")
        return {**result, "applied": True}

    def _trigger(self, run_type: str) -> str:
        rid: str = self._api(
            f"mutation($stack: ID!) {{ runTrigger(stack: $stack, runType: {run_type}) {{ id }} }}",
            stack=self._stack,
        )["runTrigger"]["id"]
        return rid

    def _proposed(self) -> dict[str, Any]:
        """Plan only. A proposed run can't be confirmed, and unlike a tracked run it never
        triggers the stack's dependents. It can't be targeted, so it plans the whole stack;
        only the approved addresses' changes are recorded."""
        rid = self._trigger("PROPOSED")
        result: dict[str, Any] = {"run": rid, "url": self._web + rid, "applied": False}
        self._planned(rid, result, plans=1)
        found = self._changes(rid)
        targets = self._plan["targets"]
        result["changes"] = [
            c
            for c in found
            if all(in_scope(a, targets) for a in (c["address"], c.get("previous_address")) if a)
        ]
        result["other_changes"] = len(found) - len(result["changes"])
        return result

    def _planned(self, rid: str, result: dict[str, Any], plans: int) -> dict[str, Any]:
        """Wait until the run has waited for confirmation `plans` times, or has ended."""

        def done(r: dict[str, Any]) -> bool:
            return r["state"] in FAILED | {"FINISHED"} or (
                r["state"] == "UNCONFIRMED" and _plans(r) >= plans
            )

        run = self._until(rid, done, self._grant.expires_at - utcnow())
        if run is None:
            self._stop(rid)
            raise ExecutorError(
                "the window ended before Spacelift finished the plan; the run was stopped and "
                f"nothing was applied ({result['url']})"
            )
        if run["state"] in FAILED:
            raise ExecutorError(f"the Spacelift run ended {run['state']} ({result['url']})")
        return run

    def _until(
        self, rid: str, done: Callable[[dict[str, Any]], bool], left: timedelta
    ) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, left.total_seconds())
        while True:
            run = self._get(rid)
            if done(run):
                return run
            if time.monotonic() >= deadline:
                return None
            self._sleep(POLL_SECONDS)

    def _get(self, rid: str) -> dict[str, Any]:
        query = (
            f"query($stack: ID!, $run: ID!) {{ stack(id: $stack) {{ run(id: $run) {{ {RUN} }} }} }}"
        )
        run: dict[str, Any] = self._api(query, stack=self._stack, run=rid)["stack"]["run"]
        return run

    def _changes(self, rid: str) -> list[dict[str, Any]]:
        query = (
            "query($stack: ID!, $run: ID!) { stack(id: $stack) { run(id: $run) { "
            "changesV3(input: {}) { resources { address previousAddress metadata { type } } } "
            "} } }"
        )
        groups = self._api(query, stack=self._stack, run=rid)["stack"]["run"]["changesV3"]
        found = []
        for group in groups:
            for res in group["resources"]:
                kind = res["metadata"]["type"]
                actions = list(CHANGE_ACTIONS.get(kind, [f"unknown:{kind}"]))
                entry: dict[str, Any] = {"address": res["address"], "actions": actions}
                # A move changes the state even when Spacelift calls it a no-op.
                previous = res.get("previousAddress")
                if previous and previous != res["address"]:
                    actions.append("move")
                    entry["previous_address"] = previous
                if actions:
                    found.append(entry)
        return found

    def _stop(self, rid: str) -> None:
        state = self._get(rid)["state"]
        if state == "UNCONFIRMED":
            self._discard(rid)
        elif state in NOT_STARTED:
            self._mutate("runCancel", rid)
        elif state not in FAILED | {"FINISHED"}:
            self._mutate("runStop", rid)

    def _discard(self, rid: str) -> None:
        self._mutate("runDiscard", rid)

    def _mutate(self, name: str, rid: str) -> None:
        self._api(
            f"mutation($stack: ID!, $run: ID!) {{ {name}(stack: $stack, run: $run) {{ id }} }}",
            stack=self._stack,
            run=rid,
        )


def _plans(run: dict[str, Any]) -> int:
    return sum(1 for t in run.get("history") or [] if t.get("state") == "UNCONFIRMED")
