"""Kubeflow pipeline that asks Weirkey for more GPUs before training.

Compile with `python training_pipeline.py`, then upload `training_pipeline.yaml`. The Kubernetes
Secret `weirkey` holds the Weirkey URL (`url`) and the pipeline's token (`token`).
"""

from kfp import compiler, dsl, kubernetes

from weirkey.kubeflow import request_access


@dsl.component(base_image="python:3.12-slim")
def train() -> None:
    print("training")


@dsl.pipeline(name="training")
def training(weirkey_system_id: str) -> None:
    gpus = request_access(
        text="scale the GPU pool for training",
        system=weirkey_system_id,
        action="kubernetes.scale",
        resources=["deployment/gpu-pool"],
        params={"replicas": 8},  # literals: KFP turns a pipeline parameter here into text
        justification=dsl.PIPELINE_JOB_NAME_PLACEHOLDER,
        execute=True,
        timeout_seconds=2 * 3600,
    )
    kubernetes.use_secret_as_env(
        gpus, "weirkey", {"url": "WEIRKEY_API_URL", "token": "WEIRKEY_TOKEN"}
    )
    train().after(gpus)


if __name__ == "__main__":
    compiler.Compiler().compile(training, "training_pipeline.yaml")
