"""Vertex AI pipeline that asks Weirkey for more GPUs before training.

`python training_pipeline.py` compiles `training_pipeline.yaml`; submit it as a service account
that can read the token secret (`roles/secretmanager.secretAccessor`):

    from google.cloud import aiplatform

    aiplatform.PipelineJob(
        display_name="training",
        template_path="training_pipeline.yaml",
        pipeline_root="gs://my-bucket/pipelines",
        parameter_values={"weirkey_system_id": "<system id>"},
    ).submit(service_account="pipelines@my-project.iam.gserviceaccount.com")
"""

from kfp import compiler, dsl

from weirkey.vertex import request_access

WEIRKEY_API_URL = "https://weirkey.example.com"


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
    gpus.set_env_variable("WEIRKEY_API_URL", WEIRKEY_API_URL)
    gpus.set_env_variable("WEIRKEY_TOKEN_SECRET", "projects/my-project/secrets/weirkey-token")
    train().after(gpus)


if __name__ == "__main__":
    compiler.Compiler().compile(training, "training_pipeline.yaml")
