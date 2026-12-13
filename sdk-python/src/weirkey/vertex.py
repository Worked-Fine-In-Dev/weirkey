"""Vertex AI Pipelines component that asks Weirkey for access mid-pipeline and waits.

The Kubeflow component from `weirkey.kubeflow`, installing `weirkey[gcp]` so the step reads the
Weirkey token from Secret Manager as the pipeline's service account. Vertex AI has no
Kubernetes Secrets to mount, so pass the secret's name instead of the token:

    from kfp import dsl
    from weirkey.vertex import request_access

    @dsl.pipeline
    def training(weirkey_system_id: str):
        gpus = request_access(
            text="scale the GPU pool for training",
            system=weirkey_system_id,
            action="kubernetes.scale",
            resources=["deployment/gpu-pool"],
            params={"replicas": 8},
        )
        gpus.set_env_variable("WEIRKEY_API_URL", "https://weirkey.example.com")
        gpus.set_env_variable("WEIRKEY_TOKEN_SECRET", "projects/my-project/secrets/weirkey-token")
        train().after(gpus)

The service account the pipeline job runs as needs `roles/secretmanager.secretAccessor` on that
secret. The step behaves as in `weirkey.kubeflow`: it fails unless approved, cancels an
undecided request after `timeout_seconds`, outputs only the request id and is never cached.
"""

import functools
from typing import Any

from weirkey._kubeflow_step import request_access as _request_access
from weirkey.kubeflow import _component_with, _uncached

__all__ = ["request_access"]

_component = _component_with("[gcp]")


@functools.wraps(_request_access)
def request_access(*args: Any, **kwargs: Any) -> Any:
    return _uncached(_component, *args, **kwargs)
