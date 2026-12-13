"""Argo Workflows: Weirkey creates a Workflow from a WorkflowTemplate that runs Weirkey's step.

The WorkflowTemplate (`config.template`, in `config.namespace`) sets the service account, checks out
the `revision` parameter and runs `weirkey terraform run` after `terraform init`; see
`examples/argo/workflow-template.yaml`. Weirkey passes the parameters `revision`, `weirkey-run-id`,
`weirkey-run-key` and `weirkey-workspace`, and sets only fields Argo's `templateReferencing: Strict`
allows, so the template's service account can't be overridden. It reaches the cluster like the
Tekton runner and may only get WorkflowTemplates and create and patch Workflows.
"""

import contextlib
import re
from typing import Any

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.terraform.tekton import BRANCH, LABEL, NAME, TIMEOUT, Tekton

GROUP, VERSION = "argoproj.io", "v1alpha1"
INSTANCE_LABEL = "workflows.argoproj.io/controller-instanceid"
LABEL_VALUE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")


class Argo(Tekton):
    name = "argo"

    def describe(self, grant: Grant) -> dict[str, Any]:
        cfg = grant.system_config
        ns, template, ref = cfg.get("namespace"), cfg.get("template"), cfg.get("ref", "main")
        if not isinstance(ns, str) or not LABEL.match(ns):
            raise InvalidInputError(f"{grant.system_name} needs config.namespace, like ci")
        if not isinstance(template, str) or not NAME.match(template):
            raise InvalidInputError(
                f"{grant.system_name} needs config.template, the WorkflowTemplate's name"
            )
        if not isinstance(ref, str) or not BRANCH.match(ref):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        instance = cfg.get("instance_id")
        if instance is not None and not (isinstance(instance, str) and LABEL_VALUE.match(instance)):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.instance_id")
        context, in_cluster = cfg.get("context"), bool(cfg.get("in_cluster"))
        return {
            # The lock's key. A context's name doesn't tell which cluster it reaches, so the same
            # namespace and template share a lock on every cluster rather than risk two runs.
            "repository": f"{ns}/{template}",
            "namespace": ns,
            "template": template,
            "instance_id": instance,
            "ref": ref,
            "in_cluster": in_cluster,
            "context": context,
        }

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        ns, template = plan["namespace"], plan["template"]
        self._call(
            plan,
            f"reading Argo WorkflowTemplate {template}",
            lambda api: api.get_namespaced_custom_object(
                GROUP, VERSION, ns, "workflowtemplates", template, _request_timeout=TIMEOUT
            ),
        )
        labels = {"app.kubernetes.io/managed-by": "weirkey"}
        if plan["instance_id"]:
            # A controller with an instance ID ignores Workflows without its label.
            labels[INSTANCE_LABEL] = plan["instance_id"]
        body = {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": "Workflow",
            "metadata": {
                "generateName": f"{template[:50]}-",
                "labels": labels,
                "annotations": {"weirkey.dev/run": run_id},
            },
            "spec": {
                "workflowTemplateRef": {"name": template},
                "arguments": {
                    "parameters": [
                        {"name": "revision", "value": plan["ref"]},
                        {"name": "weirkey-run-id", "value": run_id},
                        {"name": "weirkey-run-key", "value": run_key},
                        {"name": "weirkey-workspace", "value": plan["workspace"]},
                    ]
                },
                # A cluster's default deadline could cut off a slow apply.
                "activeDeadlineSeconds": 24 * 3600,
            },
        }
        created = self._call(
            plan,
            "creating Argo Workflows",
            lambda api: api.create_namespaced_custom_object(
                GROUP, VERSION, ns, "workflows", body, _request_timeout=TIMEOUT
            ),
        )
        name = created.get("metadata", {}).get("name") if isinstance(created, dict) else None
        if not isinstance(name, str):
            raise ExecutorError("Kubernetes created a Workflow but didn't say which")
        if not self._dashboard:
            return {"id": name, "url": None}
        return {"id": name, "url": f"{self._dashboard}/workflows/{ns}/{name}"}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # Best effort: Weirkey closed the run, so the Workflow can no longer apply anyway. Stop,
        # unlike Terminate, still runs the template's exit handlers.
        ns = plan["namespace"]
        with contextlib.suppress(ExecutorError):
            self._call(
                plan,
                "stopping Argo Workflows",
                lambda api: api.patch_namespaced_custom_object(
                    GROUP,
                    VERSION,
                    ns,
                    "workflows",
                    pipeline["id"],
                    {"spec": {"shutdown": "Stop"}},  # a merge patch, the client's default
                    _request_timeout=TIMEOUT,
                ),
            )
