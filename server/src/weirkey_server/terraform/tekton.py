"""Tekton: Weirkey creates a PipelineRun of a Pipeline whose task runs Weirkey's step.

The Pipeline (`config.pipeline`, in `config.namespace`) checks out the `revision` param and runs
`weirkey terraform run` after `terraform init`; see `examples/tekton/pipeline.yaml`. Weirkey passes
the params `revision`, `weirkey-run-id`, `weirkey-run-key` and `weirkey-workspace`, and runs the
PipelineRun as `config.service_account`. It reaches the cluster in-cluster (`config.in_cluster`) or
through WEIRKEY_KUBECONFIG and `config.context`, and may only get Pipelines and create and patch
PipelineRuns in the namespace.
"""

import contextlib
import re
from collections.abc import Callable
from typing import Any

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.terraform.ci import CiRunner
from weirkey_server.terraform.pipeline import Runs

GROUP, VERSION = "tekton.dev", "v1"
TIMEOUT = 30
LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
BRANCH = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9_./-]{0,254}$")


class Tekton(CiRunner):
    name = "tekton"
    setup = "WEIRKEY_RUNNER_TOKEN"

    def __init__(
        self,
        kubeconfig: str | None,
        dashboard_url: str | None,
        runs: Runs | None,
        api: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        super().__init__(runs)
        self._kubeconfig = kubeconfig
        self._dashboard = dashboard_url.rstrip("/") if dashboard_url else None
        self._api = api or self._default_api

    def _ready(self) -> bool:
        return True  # cluster access is checked when the PipelineRun is created

    def describe(self, grant: Grant) -> dict[str, Any]:
        cfg = grant.system_config
        ns, pipeline = cfg.get("namespace"), cfg.get("pipeline")
        ref, sa = cfg.get("ref", "main"), cfg.get("service_account", "default")
        if not isinstance(ns, str) or not LABEL.match(ns):
            raise InvalidInputError(f"{grant.system_name} needs config.namespace, like ci")
        if not isinstance(pipeline, str) or not NAME.match(pipeline):
            raise InvalidInputError(
                f"{grant.system_name} needs config.pipeline, the Tekton Pipeline's name"
            )
        if not isinstance(ref, str) or not BRANCH.match(ref):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        if not isinstance(sa, str) or not NAME.match(sa):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.service_account")
        context, in_cluster = cfg.get("context"), bool(cfg.get("in_cluster"))
        return {
            # The lock's key. A context's name doesn't tell which cluster it reaches, so the same
            # namespace and Pipeline share a lock on every cluster rather than risk two runs.
            "repository": f"{ns}/{pipeline}",
            "namespace": ns,
            "pipeline": pipeline,
            "ref": ref,
            "service_account": sa,
            "in_cluster": in_cluster,
            "context": context,
        }

    def _default_api(self, plan: dict[str, Any]) -> client.CustomObjectsApi:
        if plan.get("in_cluster"):
            cfg = client.Configuration()
            config.load_incluster_config(client_configuration=cfg)  # type: ignore[no-untyped-call]
            return client.CustomObjectsApi(client.ApiClient(cfg))
        api: client.ApiClient = config.new_client_from_config(  # type: ignore[no-untyped-call]
            config_file=self._kubeconfig, context=plan.get("context")
        )
        return client.CustomObjectsApi(api)

    def _call(self, plan: dict[str, Any], what: str, call: Callable[[Any], Any]) -> Any:
        ns = plan["namespace"]
        try:
            return call(self._api(plan))
        except ApiException as exc:
            if exc.status in (401, 403):
                raise ExecutorError(
                    f"Kubernetes refused Weirkey {what} in {ns} ({exc.status})"
                ) from None
            if exc.status == 404:
                raise ExecutorError(f"{ns} has no {what.split(' ', 1)[1]}") from None
            raise ExecutorError(
                f"Kubernetes refused Weirkey {what} in {ns} ({exc.status}): {str(exc.reason)[:300]}"
            ) from None
        except Exception as exc:  # config errors, connection failures
            raise ExecutorError(f"Kubernetes request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        ns, pipeline = plan["namespace"], plan["pipeline"]
        self._call(
            plan,
            f"reading Tekton Pipeline {pipeline}",
            lambda api: api.get_namespaced_custom_object(
                GROUP, VERSION, ns, "pipelines", pipeline, _request_timeout=TIMEOUT
            ),
        )
        body = {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": "PipelineRun",
            "metadata": {
                "generateName": f"{pipeline[:50]}-",
                "labels": {"app.kubernetes.io/managed-by": "weirkey"},
                "annotations": {"weirkey.dev/run": run_id},
            },
            "spec": {
                "pipelineRef": {"name": pipeline},
                "params": [
                    {"name": "revision", "value": plan["ref"]},
                    {"name": "weirkey-run-id", "value": run_id},
                    {"name": "weirkey-run-key", "value": run_key},
                    {"name": "weirkey-workspace", "value": plan["workspace"]},
                ],
                "taskRunTemplate": {"serviceAccountName": plan["service_account"]},
                # Tekton's default stops a run, and each of its TaskRuns, after an hour, which
                # could cut off a slow apply.
                "timeouts": {"pipeline": "24h0m0s", "tasks": "24h0m0s"},
            },
        }
        created = self._call(
            plan,
            "creating Tekton PipelineRuns",
            lambda api: api.create_namespaced_custom_object(
                GROUP, VERSION, ns, "pipelineruns", body, _request_timeout=TIMEOUT
            ),
        )
        name = created.get("metadata", {}).get("name") if isinstance(created, dict) else None
        if not isinstance(name, str):
            raise ExecutorError("Kubernetes created a PipelineRun but didn't say which")
        if not self._dashboard:
            return {"id": name, "url": None}
        return {"id": name, "url": f"{self._dashboard}/#/namespaces/{ns}/pipelineruns/{name}"}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # Best effort: Weirkey closed the run, so the PipelineRun can no longer apply anyway.
        ns = plan["namespace"]
        with contextlib.suppress(ExecutorError):
            self._call(
                plan,
                "cancelling Tekton PipelineRuns",
                lambda api: api.patch_namespaced_custom_object(
                    GROUP,
                    VERSION,
                    ns,
                    "pipelineruns",
                    pipeline["id"],
                    # A merge patch: the client's default for custom objects. Clients before 36
                    # don't accept _content_type.
                    {"spec": {"status": "Cancelled"}},
                    _request_timeout=TIMEOUT,
                ),
            )
