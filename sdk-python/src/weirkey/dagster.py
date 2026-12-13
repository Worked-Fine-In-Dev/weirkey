"""Ask Weirkey for access from a Dagster asset or op, and wait for the decision.

    from dagster import asset
    from weirkey.dagster import request_access

    @asset
    def gpu_access() -> dict:
        return request_access(
            "scale the GPU pool for training",
            system="<system id>",
            action="kubernetes.scale",
            resources=["deployment/gpu-pool"],
            params={"replicas": 8},
            execute=True,
        )

    @asset(deps=[gpu_access])
    def model() -> None: ...

It takes the same arguments as `weirkey.pipeline_step.request_access` and raises
`dagster.Failure`, without retries, unless the request is approved (or done, with `execute`). A
request still undecided after `timeout`, or when the run is terminated, is cancelled.
"""

import functools
from typing import Any

import dagster

from weirkey import pipeline_step

__all__ = ["request_access"]


@functools.wraps(pipeline_step.request_access)
def request_access(*args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        return pipeline_step.request_access(*args, **kwargs)
    except pipeline_step.AccessNotGranted as exc:
        # A retry would only file the same request again.
        raise dagster.Failure(str(exc), allow_retries=False) from exc
