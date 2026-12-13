"""A SageMaker pipeline that asks Weirkey for more GPUs, then trains once approved.

    pip install sagemaker 'weirkey[aws]'
    python pipeline.py  # creates or updates the pipeline and starts it

Run this with Python 3.12 or later, the same version as IMAGE: SageMaker pickles each step
and its image must unpickle it. The step's execution role needs secretsmanager:GetSecretValue
on the token secret.
"""

from typing import Any

from sagemaker.mlops.workflow import Pipeline
from sagemaker.mlops.workflow.function_step import step

ROLE = "arn:aws:iam::111122223333:role/ml-pipeline"
IMAGE = "111122223333.dkr.ecr.us-east-1.amazonaws.com/python:3.12"  # any image with Python 3.12
WEIRKEY = {
    "WEIRKEY_API_URL": "https://weirkey.example.com",
    "WEIRKEY_TOKEN_SECRET": "arn:aws:secretsmanager:us-east-1:111122223333:secret:weirkey-token",
}


# Longer than the Weirkey timeout, so Weirkey cancels an undecided request first.
@step(
    name="request-gpus",
    role=ROLE,
    image_uri=IMAGE,
    dependencies="requirements.txt",
    environment_variables=WEIRKEY,
    instance_type="ml.m5.large",
    max_runtime_in_seconds=7200,
)
def request_gpus() -> dict[str, Any]:
    from weirkey.pipeline_step import request_access

    # Raises unless the scale-up is approved and done, which fails the pipeline here.
    return request_access(
        "scale the GPU pool to 8 nodes for tonight's training run",
        system="00000000-0000-0000-0000-000000000000",  # the system's id, from `weirkey systems`
        action="kubernetes.scale",
        resources=["deployment/gpu-pool"],
        params={"replicas": 8},
        timeout=3600,
        execute=True,
    )


@step(
    name="train",
    role=ROLE,
    image_uri=IMAGE,
    dependencies="requirements.txt",
    instance_type="ml.m5.xlarge",
)
def train(approval: dict[str, Any]) -> None:
    print(f"training on the GPUs from Weirkey request {approval['id']}")


pipeline = Pipeline(name="train-on-more-gpus", steps=[train(request_gpus())])

if __name__ == "__main__":
    pipeline.upsert(role_arn=ROLE)
    pipeline.start()
