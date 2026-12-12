"""Dagster assets: ask Weirkey for more GPUs, then train.

Set `WEIRKEY_API_URL` and either `WEIRKEY_TOKEN` or `WEIRKEY_TOKEN_SECRET` (a cloud secret the
code location's identity can read) on the code location. Run with `dagster dev -f definitions.py`.
"""

from dagster import Definitions, asset

from weirkey.dagster import request_access


# Ask inside the asset that needs the GPUs: a separate upstream asset would be skipped when
# someone materializes only this one.
@asset
def model() -> None:
    access = request_access(
        "scale the GPU pool to 8 nodes for tonight's training run",
        system="00000000-0000-0000-0000-000000000000",
        action="kubernetes.scale",
        resources=["deployment/gpu-pool"],
        params={"replicas": 8},
        timeout=3600,
        execute=True,
    )
    print(f"training on the GPUs from Weirkey request {access['id']}")


defs = Definitions(assets=[model])
