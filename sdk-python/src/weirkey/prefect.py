"""A Prefect task that asks Weirkey for access and waits for the decision.

    from prefect import flow
    from weirkey.prefect import request_access

    @flow
    def training() -> None:
        request_access(
            "scale the GPU pool for training",
            system="<system id>",
            action="kubernetes.scale",
            resources=["deployment/gpu-pool"],
            params={"replicas": 8},
            execute=True,
        )
        train()

It takes the same arguments as `weirkey.pipeline_step.request_access` and fails, raising
`AccessNotGranted`, unless the request is approved (or done, with `execute`). A request still
undecided after `timeout` is cancelled. The task is never cached or retried, so every run asks
again.
"""

from prefect import task
from prefect.cache_policies import NO_CACHE

from weirkey.pipeline_step import AccessNotGranted
from weirkey.pipeline_step import request_access as _request_access

__all__ = ["AccessNotGranted", "request_access"]

request_access = task(
    _request_access,
    name="weirkey-request-access",
    cache_policy=NO_CACHE,
    retries=0,
    persist_result=False,
)
