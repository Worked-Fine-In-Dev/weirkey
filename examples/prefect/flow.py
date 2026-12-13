"""Prefect flow: ask Weirkey for more GPUs, then train.

Set `WEIRKEY_API_URL` and either `WEIRKEY_TOKEN` or `WEIRKEY_TOKEN_SECRET` (a cloud secret the
worker's identity can read) in the work pool's environment. Run with `python flow.py`.
"""

from prefect import flow, task

from weirkey.prefect import request_access


@task
def train(request_id: str) -> None:
    print(f"training on the GPUs from Weirkey request {request_id}")


@flow(log_prints=True)
def training() -> None:
    approval = request_access(
        "scale the GPU pool to 8 nodes for tonight's training run",
        system="00000000-0000-0000-0000-000000000000",
        action="kubernetes.scale",
        resources=["deployment/gpu-pool"],
        params={"replicas": 8},
        timeout=3600,
        execute=True,
    )
    train(approval["id"])


if __name__ == "__main__":
    training()
