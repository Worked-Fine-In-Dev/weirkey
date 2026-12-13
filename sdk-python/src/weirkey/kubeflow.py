"""Kubeflow Pipelines component that asks Weirkey for access mid-pipeline and waits.

    from kfp import dsl, kubernetes
    from weirkey.kubeflow import request_access

    @dsl.pipeline
    def training(weirkey_system_id: str):
        gpus = request_access(
            text="scale the GPU pool for training",
            system=weirkey_system_id,
            action="kubernetes.scale",
            resources=["deployment/gpu-pool"],
            params={"replicas": 8},
            justification=dsl.PIPELINE_JOB_NAME_PLACEHOLDER,
        )
        kubernetes.use_secret_as_env(
            gpus, "weirkey", {"url": "WEIRKEY_API_URL", "token": "WEIRKEY_TOKEN"}
        )
        train().after(gpus)

The step fails unless the request is approved (completed, with `execute=True`), and cancels a
request still undecided after `timeout_seconds`. Its output is only the request id, so no
credential is stored as a pipeline artifact. The step is never cached.
"""

import functools
from importlib.metadata import version
from typing import Any

from kfp import dsl
from kfp.dsl.pipeline_task import TaskState

from weirkey._kubeflow_step import request_access as _request_access

__all__ = ["BASE_IMAGE", "request_access"]

BASE_IMAGE = "python:3.12-slim"


def _component_with(extras: str) -> Any:
    return dsl.component(
        base_image=BASE_IMAGE, packages_to_install=[f"weirkey{extras}=={version('weirkey')}"]
    )(_request_access)


def _uncached(component: Any, *args: Any, **kwargs: Any) -> Any:
    # A cached step would reuse an earlier run's request instead of asking again.
    task = component(*args, **kwargs)
    if task.state != TaskState.FINAL:  # KFP's local runner has already run it
        task.set_caching_options(False)
    return task


_component = _component_with("")


@functools.wraps(_request_access)
def request_access(*args: Any, **kwargs: Any) -> Any:
    return _uncached(_component, *args, **kwargs)
