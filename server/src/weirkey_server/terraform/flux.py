"""Flux: Weirkey approves a Tofu Controller plan only if it matches the approved request.

The [Tofu Controller](https://flux-iac.github.io/tofu-controller/) (Flux's Terraform
controller) plans a `Terraform` object (`config.terraform` in `config.namespace`) from its
GitOps source, and with `spec.approvePlan` unset it waits for someone to approve the plan.
Weirkey asks for a reconcile, reads the pending plan's JSON (`spec.storeReadablePlan: json`),
checks every change against the approval, and only then sets `spec.approvePlan` to that plan's
ID. The controller keeps the state, the cloud credentials and the runner pods. A plan that
doesn't match stays pending and unapproved. Weirkey may only get and patch that one object and
get its JSON plan Secret.
"""

import base64
import json
import logging
import time
import zlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from weirkey_server import evidence
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import RUN_GRACE, Grant
from weirkey_server.models import FluxApproval, utcnow
from weirkey_server.terraform import changes, check
from weirkey_server.terraform.hcp import MARGIN, POLL_SECONDS
from weirkey_server.terraform.tekton import LABEL, NAME

log = logging.getLogger(__name__)

GROUP, VERSION, PLURAL = "infra.contrib.fluxcd.io", "v1alpha2", "terraforms"
TIMEOUT = 30
REQUESTED_AT = "reconcile.fluxcd.io/requestedAt"
APPLIED = "TerraformAppliedSucceed"
# Kubernetes caps a Secret at 1 MiB, so its base64 is under 1.5 MiB; the cap on the
# gunzipped JSON keeps a gzip bomb from exhausting Weirkey's memory.
MAX_SECRET = 3 << 19
MAX_PLAN = 16 << 20
# A run watching an apply records it's alive every poll; one silent this long has stopped (its
# pod died), so its approval is withdrawn. Longer than a poll plus a stalled request.
LEFT_OVER = timedelta(seconds=3 * TIMEOUT)


def plan_id(revision: str) -> str:
    """The Tofu Controller's ID for a plan of `revision` (its planid.GetPlanID)."""
    parts = revision.split("@")
    if len(parts) == 2:
        digest = parts[1].split(":")
        return f"plan-{parts[0]}-{digest[1][:10] if len(digest) > 1 else ''}"
    parts = revision.split("/")
    if len(parts) == 2:
        return f"plan-{parts[0]}-{parts[1][:10]}"
    return f"plan-{revision[:10]}"


def _gunzip(data: bytes) -> bytes | None:
    """`data` gunzipped, or None if that's more than MAX_PLAN bytes."""
    inflate = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    out = inflate.decompress(data, MAX_PLAN)
    if not inflate.eof and (inflate.unconsumed_tail or len(out) >= MAX_PLAN):
        return None
    if not inflate.eof or inflate.unused_data:
        raise ValueError("truncated or trailing gzip data")
    return out


def _directory(path: Any) -> str:
    path = str(path or "").strip()
    while path.startswith("./"):
        path = path[2:]
    return path.strip("/") or "."


def _condition(tf: dict[str, Any], kind: str) -> dict[str, Any]:
    for c in (tf.get("status") or {}).get("conditions") or []:
        if c.get("type") == kind:
            return dict(c)
    return {}


class Flux:
    name = "flux"

    def __init__(
        self,
        kubeconfig: str | None,
        api: Callable[[dict[str, Any]], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        approvals: sessionmaker[Session] | None = None,
    ) -> None:
        self._kubeconfig = kubeconfig
        self._api = api or self._default_api
        self._sleep = sleep
        self._approvals = approvals

    def describe(self, grant: Grant) -> dict[str, Any]:
        cfg = grant.system_config
        ns, name = cfg.get("namespace"), cfg.get("terraform")
        if not isinstance(ns, str) or not LABEL.match(ns):
            raise InvalidInputError(f"{grant.system_name} needs config.namespace, like flux-system")
        if not isinstance(name, str) or not NAME.match(name):
            raise InvalidInputError(
                f"{grant.system_name} needs config.terraform, the Terraform object's name"
            )
        return {
            "namespace": ns,
            "terraform": name,
            "in_cluster": bool(cfg.get("in_cluster")),
            "context": cfg.get("context"),
        }

    def _default_api(self, plan: dict[str, Any]) -> "Kube":
        if plan.get("in_cluster"):
            cfg = client.Configuration()
            config.load_incluster_config(client_configuration=cfg)  # type: ignore[no-untyped-call]
            return Kube(client.ApiClient(cfg))
        api: client.ApiClient = config.new_client_from_config(  # type: ignore[no-untyped-call]
            config_file=self._kubeconfig, context=plan.get("context")
        )
        return Kube(api)

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        try:
            api = self._api(plan)
        except Exception as exc:  # config errors
            raise ExecutorError(f"Kubernetes request failed: {type(exc).__name__}") from None
        return _Run(api, grant, plan, self._sleep, self._approvals).carry_out()

    def recover(self) -> None:
        """Withdraw approvals that runs which stopped (a pod restart) left on Terraform objects.

        Runs at startup and on every sweep; a run still watching its apply keeps its approval.
        """
        if self._approvals is None:
            return
        with self._approvals() as s:
            rows = list(s.scalars(select(FluxApproval)))
            s.expunge_all()
            s.rollback()
        cutoff = utcnow() - LEFT_OVER
        for row in rows:
            if row.seen_at > cutoff:
                continue
            try:
                withdrawn = self._withdraw_left_over(row, cutoff)
            except Exception as exc:
                log.warning(
                    "couldn't withdraw the approval left on Terraform %s/%s (%s); will retry",
                    row.namespace,
                    row.terraform,
                    type(exc).__name__,
                )
                continue
            with self._approvals() as s:
                s.execute(delete(FluxApproval).where(FluxApproval.id == row.id))
                # Only the one worker whose guarded patch cleared the approval logs it.
                if withdrawn:
                    evidence.record(
                        s,
                        "terraform.approval_withdrawn",
                        request_id=row.request_id,
                        actor_id=None,
                        payload={
                            "terraform": f"{row.namespace}/{row.terraform}",
                            "plan": row.plan,
                            "reason": "Weirkey stopped watching the apply",
                        },
                    )
                s.commit()

    def _withdraw_left_over(self, row: FluxApproval, cutoff: datetime) -> bool:
        """Clear spec.approvePlan if it still holds the left-over plan; raises to retry later.

        True if it was cleared.
        """
        api = self._api(
            {
                "namespace": row.namespace,
                "terraform": row.terraform,
                "in_cluster": row.in_cluster,
                "context": row.context,
            }
        )
        args = (GROUP, VERSION, row.namespace, PLURAL, row.terraform)
        try:
            tf = cast(
                dict[str, Any],
                api.objects.get_namespaced_custom_object(*args, _request_timeout=TIMEOUT),
            )
        except ApiException as exc:
            if exc.status == 404:
                return False  # no object, no approval
            raise
        if (tf.get("spec") or {}).get("approvePlan") != row.plan:
            return False  # withdrawn already, or a later run's
        # Read after the object: a run records its approval before making it, so a run that
        # approved this same plan again is found here and keeps its approval.
        assert self._approvals is not None  # noqa: S101 - only recover() calls this
        with self._approvals() as s:
            watched = s.scalar(
                select(FluxApproval.id).where(
                    FluxApproval.id != row.id,
                    FluxApproval.namespace == row.namespace,
                    FluxApproval.terraform == row.terraform,
                    FluxApproval.in_cluster == row.in_cluster,
                    FluxApproval.context.is_(None)
                    if row.context is None
                    else FluxApproval.context == row.context,
                    FluxApproval.seen_at > cutoff,
                )
            )
            s.rollback()
        if watched is not None:
            return False
        # Fails if the object changed since it was read, so a newer approval isn't cleared.
        rv = tf["metadata"]["resourceVersion"]
        body = {"metadata": {"resourceVersion": rv}, "spec": {"approvePlan": None}}
        api.objects.patch_namespaced_custom_object(*args, body, _request_timeout=TIMEOUT)
        log.warning(
            "withdrew approval %s that a stopped run left on Terraform %s/%s",
            row.plan,
            row.namespace,
            row.terraform,
        )
        return True


class Kube:
    def __init__(self, api: client.ApiClient) -> None:
        self.objects = client.CustomObjectsApi(api)
        self.core = client.CoreV1Api(api)


class _Run:
    def __init__(
        self,
        api: Any,
        grant: Grant,
        plan: dict[str, Any],
        sleep: Callable[[float], None],
        approvals: sessionmaker[Session] | None = None,
    ) -> None:
        self._objects, self._core = api.objects, api.core
        self._grant, self._plan, self._sleep = grant, plan, sleep
        self._ns, self._name = plan["namespace"], plan["terraform"]
        self._ref = f"Terraform {self._ns}/{self._name}"
        self._approvals = approvals
        self._record: str | None = None  # this run's FluxApproval row
        self._maybe_approved = False

    def carry_out(self) -> dict[str, Any]:
        try:
            return self._carry_out()
        finally:
            # Kept while the approval may still be live, so the sweeper withdraws it.
            if not self._maybe_approved:
                self._forget()

    def _remember(self, pending: str) -> None:
        """Record the approval before making it, so a restart can find and withdraw it."""
        if self._approvals is None:
            return
        try:
            with self._approvals() as s:
                if self._record is None:
                    row = FluxApproval(
                        request_id=self._grant.request_id,
                        namespace=self._ns,
                        terraform=self._name,
                        in_cluster=bool(self._plan.get("in_cluster")),
                        context=self._plan.get("context"),
                        plan=pending,
                    )
                    s.add(row)
                    s.commit()
                    self._record = row.id
                else:
                    values = {"plan": pending, "seen_at": utcnow()}
                    s.execute(
                        update(FluxApproval).where(FluxApproval.id == self._record).values(values)
                    )
                    s.commit()
        except Exception as exc:
            raise ExecutorError(
                f"Weirkey couldn't record its approval of {self._ref} ({type(exc).__name__}); "
                "nothing was approved"
            ) from None

    def _alive(self) -> None:
        if self._approvals is None or self._record is None:
            return
        try:
            with self._approvals() as s:
                stmt = update(FluxApproval).where(FluxApproval.id == self._record)
                s.execute(stmt.values(seen_at=utcnow()))
                s.commit()
        except Exception as exc:  # the sweeper may then withdraw the approval, which is safe
            log.warning("couldn't record that Weirkey still watches %s (%s)", self._ref, exc)

    def _forget(self) -> None:
        if self._approvals is None or self._record is None:
            return
        try:
            with self._approvals() as s:
                s.execute(delete(FluxApproval).where(FluxApproval.id == self._record))
                s.commit()
            self._record = None
        except Exception as exc:  # the sweeper finds the approval already withdrawn
            log.warning("couldn't remove the approval record of %s (%s)", self._ref, exc)

    def _carry_out(self) -> dict[str, Any]:
        plan, grant = self._plan, self._grant
        requested = datetime.now(UTC).isoformat()
        # An approval left from an earlier run would let the controller apply any plan at its
        # revision, so it's withdrawn before asking for a fresh plan.
        self._patch(
            {"metadata": {"annotations": {REQUESTED_AT: requested}}, "spec": {"approvePlan": None}}
        )
        result: dict[str, Any] = {"terraform": self._ref, "applied": False}
        while True:
            # The approval allows starting a change only within the window.
            tf = self._wait(lambda t: _handled(t, requested), grant.expires_at - utcnow())
            if tf is None:
                raise ExecutorError(
                    f"the window ended before the Tofu Controller planned {self._ref}; nothing "
                    "was approved"
                )
            status = tf.get("status") or {}
            pending = (status.get("plan") or {}).get("pending") or ""
            if not pending:
                # Plan may still describe an earlier pass; Ready is reset by every pass.
                ready = _condition(tf, "Ready")
                if ready.get("status") != "False":
                    return {**result, "changes": []}
                raise ExecutorError(
                    f"the Tofu Controller has no pending plan for {self._ref}: "
                    f"{str(ready.get('message') or 'see its status')[:300]}"
                )
            if pending != plan_id(status.get("lastPlannedRevision") or ""):
                raise ExecutorError(f"the pending plan of {self._ref} isn't its latest plan")
            result["plan"] = pending
            result["revision"] = status.get("lastPlannedRevision")
            found = changes(self._plan_json(tf, pending))
            result["changes"] = found
            check(found, plan["targets"], plan["action"])
            if plan["action"] == "terraform.plan":
                return result
            self._remember(pending)
            # Raises before approving if the status can't be read; the approval stays withdrawn.
            if grant.cancelled():
                raise ExecutorError(
                    f"the request was cancelled before Weirkey approved the plan of {self._ref}; "
                    "nothing was approved or applied"
                )
            # Checked last: recording and the cancel check use the database and can outlast the
            # window.
            if utcnow() >= grant.expires_at:
                raise ExecutorError(
                    "the window ended before Weirkey finished checking the plan; nothing was "
                    "approved"
                )
            # Fails if the object changed since it was read, so only the checked plan is approved.
            rv = tf["metadata"]["resourceVersion"]
            body = {"metadata": {"resourceVersion": rv}, "spec": {"approvePlan": pending}}
            self._maybe_approved = True
            try:
                self._objects.patch_namespaced_custom_object(
                    GROUP, VERSION, self._ns, PLURAL, self._name, body, _request_timeout=TIMEOUT
                )
            except ApiException as exc:
                if exc.status == 409:
                    self._maybe_approved = False
                    continue  # the controller moved on; check the plan it has now
                if (exc.status or 500) < 500:  # refused, so nothing was approved
                    self._maybe_approved = False
                    raise self._refused("approving the plan of", exc) from None
                withdrawn = self._withdraw_approval()  # the patch may have been applied anyway
                why = f"approving its plan failed ({exc.status})"
                raise self._unknown(why, withdrawn, result) from None
            except Exception as exc:  # connection failures
                withdrawn = self._withdraw_approval()
                why = f"approving its plan failed ({type(exc).__name__})"
                raise self._unknown(why, withdrawn, result) from None
            break

        # From here the apply is the controller's; Weirkey reports it but never cancels it.
        # An earlier apply of this revision leaves the same plan ID; this run's apply moves the
        # Apply condition (to Progressing and back), which gives it a new transition time.
        before = _condition(tf, "Apply").get("lastTransitionTime")
        why, withdrawn = "Weirkey stopped watching before the apply ended", False
        try:
            left = grant.expires_at + RUN_GRACE - MARGIN - utcnow()
            done: dict[str, Any] | None = self._wait(
                lambda t: _applied(t, pending, before) is not None, left
            )
        except ExecutorError as exc:
            done, why = None, f"Weirkey stopped watching after a failed read: {exc.detail}"
        finally:
            # On every exit, even a timeout or a failed read: the approval is never left for a
            # later plan at this revision. An apply the controller already started goes on.
            withdrawn = self._withdraw_approval()
        if done is None:
            raise self._unknown(why, withdrawn, result)
        failed = _applied(done, pending, before)
        if failed:
            raise ExecutorError(
                f"the Tofu Controller's apply of {self._ref} failed: {failed}"
                + ("" if withdrawn else f". {self._still_approved()}")
            )
        if not withdrawn:
            return {**result, "applied": True, "warning": self._still_approved()}
        return {**result, "applied": True}

    def _unknown(self, why: str, withdrawn: bool, result: dict[str, Any]) -> ExecutorError:
        """The controller may or may not apply the approved plan; only its status can tell."""
        if withdrawn:
            left = "The approval was withdrawn, but the Tofu Controller may have taken it up first"
        else:
            left = self._still_approved()
        checked = ", ".join(f"{c['address']} ({'+'.join(c['actions'])})" for c in result["changes"])
        return ExecutorError(
            f"outcome unknown: {why}. {left}: check {self._ref}. The approved plan was "
            f"{result['plan']} at revision {result['revision']}, with changes: {checked}"
        )

    def _still_approved(self) -> str:
        return (
            "Weirkey couldn't withdraw the approval, so it may still be live: remove "
            f"spec.approvePlan from {self._ref} by hand"
        )

    def _withdraw_approval(self) -> bool:
        """Clear spec.approvePlan once Weirkey stops watching, so no later plan can reuse it."""
        try:
            self._objects.patch_namespaced_custom_object(
                GROUP,
                VERSION,
                self._ns,
                PLURAL,
                self._name,
                {"spec": {"approvePlan": None}},
                _request_timeout=TIMEOUT,
            )
        except Exception as exc:  # the apply's outcome stands either way
            log.warning(
                "couldn't clear spec.approvePlan of %s (%s); remove it by hand",
                self._ref,
                type(exc).__name__,
            )
            return False
        self._maybe_approved = False
        return True

    def _get(self) -> dict[str, Any]:
        try:
            tf = cast(
                dict[str, Any],
                self._objects.get_namespaced_custom_object(
                    GROUP, VERSION, self._ns, PLURAL, self._name, _request_timeout=TIMEOUT
                ),
            )
        except ApiException as exc:
            raise self._refused("reading", exc) from None
        except Exception as exc:  # connection failures
            raise ExecutorError(f"Kubernetes request failed: {type(exc).__name__}") from None
        spec = tf.get("spec") or {}
        if spec.get("approvePlan") == "disable":
            raise ExecutorError(f"{self._ref} only detects drift (approvePlan: disable)")
        if spec.get("approvePlan") == "auto" or spec.get("force"):
            raise ExecutorError(
                f"{self._ref} applies plans without approval (approvePlan: auto or force); "
                "Weirkey can't hold back a plan that doesn't match"
            )
        if spec.get("storeReadablePlan") != "json":
            raise ExecutorError(f"{self._ref} needs spec.storeReadablePlan: json")
        if _directory(spec.get("path")) != _directory(self._plan["workspace"]):
            raise ExecutorError(
                f"{self._ref} plans {_directory(spec.get('path'))}, not the approved workspace "
                f"{self._plan['workspace']}"
            )
        return tf

    def _patch(self, body: dict[str, Any]) -> None:
        self._get()
        try:
            self._objects.patch_namespaced_custom_object(
                GROUP, VERSION, self._ns, PLURAL, self._name, body, _request_timeout=TIMEOUT
            )
        except ApiException as exc:
            raise self._refused("requesting a plan of", exc) from None

    def _wait(self, done: Callable[[dict[str, Any]], bool], left: Any) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, left.total_seconds())
        while True:
            self._alive()
            tf = self._get()
            if done(tf):
                return tf
            if time.monotonic() >= deadline:
                return None
            self._sleep(POLL_SECONDS)

    def _plan_json(self, tf: dict[str, Any], pending: str) -> dict[str, Any]:
        workspace = (tf.get("spec") or {}).get("workspace") or "default"
        secret = f"tfplan-{workspace}-{self._name}.json"
        try:
            found = self._core.read_namespaced_secret(secret, self._ns, _request_timeout=TIMEOUT)
        except ApiException as exc:
            if exc.status == 404:
                raise ExecutorError(f"{self._ns} has no JSON plan {secret}") from None
            raise self._refused(f"reading Secret {secret} of", exc) from None
        annotations = (found.metadata.annotations if found.metadata else None) or {}
        if annotations.get("savedPlan") != pending:
            raise ExecutorError(f"the JSON plan in {secret} isn't the pending plan {pending}")
        too_large = ExecutorError(f"the JSON plan of {self._ref} is too large for Weirkey to read")
        encoded = (found.data or {}).get("tfplan")
        if "infra.contrib.fluxcd.io/plan-chunk" in annotations or len(encoded or "") > MAX_SECRET:
            raise too_large
        try:
            raw = base64.b64decode(cast(str, encoded))
            plan = _gunzip(raw) if annotations.get("encoding") == "gzip" else raw
            if plan is None:
                raise too_large
            doc = json.loads(plan)
        except (TypeError, ValueError, OSError, zlib.error) as exc:
            raise ExecutorError(
                f"unreadable JSON plan in {secret} ({type(exc).__name__})"
            ) from None
        if not isinstance(doc, dict):
            raise ExecutorError(f"unreadable JSON plan in {secret}")
        return doc

    def _refused(self, what: str, exc: ApiException) -> ExecutorError:
        if exc.status in (401, 403):
            return ExecutorError(f"Kubernetes refused Weirkey {what} {self._ref} ({exc.status})")
        if exc.status == 404:
            return ExecutorError(f"there is no {self._ref}")
        return ExecutorError(
            f"Kubernetes refused Weirkey {what} {self._ref} ({exc.status}): {str(exc.reason)[:300]}"
        )


def _handled(tf: dict[str, Any], requested: str) -> bool:
    return (tf.get("status") or {}).get("lastHandledReconcileAt") == requested


def _applied(tf: dict[str, Any], pending: str, before: Any) -> str | None:
    """None while the apply runs, "" once it succeeded, else the controller's message."""
    status = tf.get("status") or {}
    applied = _condition(tf, "Apply")
    plan = status.get("plan") or {}
    # A plan ID names a revision, so lastApplied can already hold it from an earlier apply;
    # the controller clears pending once it applied this one.
    if (
        plan.get("pending") != pending
        and plan.get("lastApplied") == pending
        and applied.get("reason") == APPLIED
        and applied.get("lastTransitionTime") not in (None, before)
    ):
        return ""
    # Ready waits for the approval until the controller takes it up, so False is this pass's.
    ready = _condition(tf, "Ready")
    if ready.get("status") == "False":
        return str(ready.get("message") or ready.get("reason") or "not ready")[:500]
    return None
