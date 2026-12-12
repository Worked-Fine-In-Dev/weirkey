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
credential is stored as a pipeline artifact.
"""

from importlib.metadata import version

from kfp import dsl

from weirkey._kubeflow_step import request_access as _request_access

__all__ = ["BASE_IMAGE", "request_access"]

BASE_IMAGE = "python:3.12-slim"

request_access = dsl.component(
    base_image=BASE_IMAGE, packages_to_install=[f"weirkey=={version('weirkey')}"]
)(_request_access)
