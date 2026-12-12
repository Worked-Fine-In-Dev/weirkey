"""Dagster assets: ask Weirkey for more GPUs, then train.

Set `WEIRKEY_API_URL` and either `WEIRKEY_TOKEN` or `WEIRKEY_TOKEN_SECRET` (a cloud secret the
code location's identity can read) on the code location. Run with `dagster dev -f definitions.py`.
"""

from typing import Any

from dagster import Definitions, asset

from weirkey.dagster import request_access


@asset
def gpu_access() -> dict[str, Any]:
    return request_access(
        "scale the GPU pool to 8 nodes for tonight's training run",
        system="00000000-0000-0000-0000-000000000000",
        action="kubernetes.scale",
        resources=["deployment/gpu-pool"],
        params={"replicas": 8},
        timeout=3600,
        execute=True,
    )


@asset(deps=[gpu_access])
def model() -> None:
    print("training")


defs = Definitions(assets=[gpu_access, model])
