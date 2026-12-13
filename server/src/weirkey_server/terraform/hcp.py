"""HCP Terraform and Terraform Enterprise, through their runs API.

The token needs to start and apply runs in the configured workspaces and to read their plans
(the JSON plan needs a team or user token with admin access to the workspace).
"""

import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import httpx

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import RUN_GRACE, Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import changes, check

TIMEOUT = 30.0
POLL_SECONDS = 5.0
# Weirkey stops waiting this long before its sweeper would give up on the request.
MARGIN = timedelta(seconds=30)
FAILED = {"errored", "discarded", "canceled", "force_canceled", "policy_soft_failed"}
# Waiting for someone in HCP Terraform to override a failed policy check.
NEEDS_OVERRIDE = {"policy_override", "tf_policy_override"}


class HcpTerraform:
    name = "hcp-terraform"

    def __init__(
        self,
        token: str | None,
        address: str = "https://app.terraform.io",
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token = token
        self._address = address.rstrip("/")
        self._transport = transport
        self._sleep = sleep

    def describe(self, grant: Grant) -> dict[str, Any]:
        org = grant.system_config.get("organization")
        if not isinstance(org, str) or not org:
            raise InvalidInputError(f"{grant.system_name} has no organization in its config")
        return {"organization": org}

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        if not self._token:
            raise ExecutorError("HCP Terraform is not set up here; set WEIRKEY_HCP_TERRAFORM_TOKEN")
        with httpx.Client(
            base_url=f"{self._address}/api/v2",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/vnd.api+json",
            },
            timeout=TIMEOUT,
            transport=self._transport,
        ) as http:
            try:
                run = _Run(http, self._transport, self._address, grant, plan, self._sleep)
                return run.carry_out()
            except httpx.HTTPError as exc:
                raise ExecutorError(f"HCP Terraform request failed: {exc}") from exc


class _Run:
    def __init__(
        self,
        http: httpx.Client,
        transport: httpx.BaseTransport | None,
        address: str,
        grant: Grant,
        plan: dict[str, Any],
        sleep: Callable[[float], None],
    ) -> None:
        self._http, self._grant, self._plan, self._sleep = http, grant, plan, sleep
        self._web = f"{address}/app/{quote(plan['organization'], safe='')}/workspaces/" + quote(
            plan["workspace"], safe=""
        )
        self._transport = transport

    def carry_out(self) -> dict[str, Any]:
        plan, grant = self._plan, self._grant
        org, ws = quote(plan["organization"], safe=""), quote(plan["workspace"], safe="")
        workspace = self._call("GET", f"/organizations/{org}/workspaces/{ws}")["data"]["id"]
        attributes = {
            "message": f"Weirkey request {grant.request_id}",
            "target-addrs": plan["targets"],
            "auto-apply": False,
            "plan-only": plan["action"] == "terraform.plan",
            "is-destroy": plan["action"] == "terraform.destroy",
        }
        body = {
            "data": {
                "type": "runs",
                "attributes": attributes,
                "relationships": {"workspace": {"data": {"type": "workspaces", "id": workspace}}},
            }
        }
        run = self._call("POST", "/runs", json=body)["data"]
        rid = run["id"]
        result: dict[str, Any] = {"run": rid, "url": f"{self._web}/runs/{rid}", "applied": False}

        # The approval allows starting a change only within the window.
        run = self._until(rid, _planned, grant.expires_at - utcnow())
        if run is None:
            self._stop(rid)
            raise ExecutorError(
                "the window ended before HCP Terraform finished the plan; the run was "
                f"cancelled and nothing was applied ({result['url']})"
            )
        status = run["attributes"]["status"]
        if status in FAILED:
            raise ExecutorError(f"the HCP Terraform run ended {status} ({result['url']})")
        if status in NEEDS_OVERRIDE:
            self._discard(rid)
            raise ExecutorError(
                "an HCP Terraform policy check failed; Weirkey discarded the run and nothing "
                f"was applied ({result['url']})"
            )
        try:
            found = changes(self._plan_json(rid))
            result["changes"] = found
            check(found, plan["targets"], plan["action"])
            if _confirmable(run) and grant.cancelled():
                raise ExecutorError(
                    "the request was cancelled before Weirkey confirmed the run; Weirkey "
                    f"discarded it and nothing was applied ({result['url']})"
                )
            # Checked last: the cancel check reads the database and can outlast the window.
            if _confirmable(run) and utcnow() >= grant.expires_at:
                raise ExecutorError(
                    "the window ended before Weirkey finished checking the plan; nothing was "
                    f"applied ({result['url']})"
                )
        except Exception:
            # A run left waiting for confirmation blocks every later run in the workspace.
            if _confirmable(run):
                self._discard(rid)
            raise
        if not _confirmable(run):
            return result  # plan-only, or nothing to change
        comment = f"Approved in Weirkey request {grant.request_id}"
        self._call("POST", f"/runs/{rid}/actions/apply", json={"comment": comment})

        # From here the apply is the runner's; Weirkey reports it but never cancels it.
        left = grant.expires_at + RUN_GRACE - MARGIN - utcnow()
        run = self._until(rid, lambda r: r["attributes"]["status"] in FAILED | {"applied"}, left)
        if run is None:
            return {**result, "status": "applying"}
        status = run["attributes"]["status"]
        if status != "applied":
            raise ExecutorError(f"the HCP Terraform apply ended {status} ({result['url']})")
        return {**result, "applied": True}

    def _until(
        self, rid: str, done: Callable[[dict[str, Any]], bool], left: timedelta
    ) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, left.total_seconds())
        while True:
            run: dict[str, Any] = self._call("GET", f"/runs/{rid}")["data"]
            if done(run):
                return run
            if time.monotonic() >= deadline:
                return None
            self._sleep(POLL_SECONDS)

    def _plan_json(self, rid: str) -> dict[str, Any]:
        resp = self._http.get(f"/runs/{rid}/plan/json-output")
        if resp.status_code != 307 or "location" not in resp.headers:
            raise ExecutorError(
                f"HCP Terraform returned no JSON plan ({resp.status_code}); the token needs "
                "admin access to the workspace"
            )
        # A temporary signed URL, fetched without the token.
        # Errors leave the URL out: it works without the token until it expires.
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as plain:
                got = plain.get(resp.headers["location"])
            if not got.is_success:
                raise ExecutorError(
                    f"downloading the HCP Terraform plan failed ({got.status_code})"
                )
            doc: dict[str, Any] = got.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ExecutorError(
                f"downloading the HCP Terraform plan failed ({type(exc).__name__})"
            ) from None
        return doc

    def _stop(self, rid: str) -> None:
        run = self._call("GET", f"/runs/{rid}")["data"]
        actions = run["attributes"].get("actions") or {}
        if actions.get("is-discardable"):
            self._discard(rid)
        elif actions.get("is-cancelable"):
            self._call("POST", f"/runs/{rid}/actions/cancel", json={"comment": "window ended"})

    def _discard(self, rid: str) -> None:
        comment = f"Discarded by Weirkey request {self._grant.request_id}"
        self._call("POST", f"/runs/{rid}/actions/discard", json={"comment": comment})

    def _call(self, method: str, path: str, **kw: Any) -> Any:
        resp = self._http.request(method, path, **kw)
        if resp.status_code >= 400:
            try:
                errors = resp.json().get("errors") or []
                detail = "; ".join(e.get("detail") or e.get("title") or "" for e in errors)
            except ValueError:
                detail = resp.text[:500]
            if resp.status_code == 404:
                detail = "not found, or the token can't see it"
            raise ExecutorError(f"HCP Terraform {method} {path}: {resp.status_code} {detail}")
        return resp.json() if resp.content else None


def _confirmable(run: dict[str, Any]) -> bool:
    return bool((run["attributes"].get("actions") or {}).get("is-confirmable"))


def _planned(run: dict[str, Any]) -> bool:
    status = run["attributes"]["status"]
    return (
        _confirmable(run)
        or status in FAILED
        or status in NEEDS_OVERRIDE
        or status == "planned_and_finished"
    )
