"""Compiles a pipeline with the Kubeflow component. Needs kfp and kfp-kubernetes, which pin
an older Kubernetes client than the server, so CI runs it in its own environment."""

from importlib.metadata import version
from pathlib import Path

import pytest
import yaml
from kfp import compiler, dsl, kubernetes

from weirkey import kubeflow
from weirkey.kubeflow import request_access


@dsl.component(base_image="python:3.12-slim")
def train() -> None: ...


@dsl.pipeline
def training() -> None:
    gpus = request_access(
        text="scale the GPU pool for training",
        system="ml-prod",
        action="kubernetes.scale",
        resources=["deployment/gpu-pool"],
        params={"replicas": 8},
        justification=dsl.PIPELINE_JOB_NAME_PLACEHOLDER,
    )
    kubernetes.use_secret_as_env(
        gpus, "weirkey", {"url": "WEIRKEY_API_URL", "token": "WEIRKEY_TOKEN"}
    )
    train().after(gpus)


def test_compiles(tmp_path: Path) -> None:
    out = tmp_path / "pipeline.yaml"
    compiler.Compiler().compile(training, str(out))
    spec, platform = yaml.safe_load_all(out.read_text())
    component = spec["components"]["comp-request-access"]
    inputs = component["inputDefinitions"]["parameters"]
    assert inputs["text"]["parameterType"] == "STRING"
    assert inputs["resources"]["parameterType"] == "LIST" and inputs["resources"]["isOptional"]
    assert inputs["timeout_seconds"]["defaultValue"] == 3600
    assert component["outputDefinitions"]["parameters"]["Output"]["parameterType"] == "STRING"
    assert spec["root"]["dag"]["tasks"]["request-access"]["cachingOptions"] == {}
    assert spec["root"]["dag"]["tasks"]["train"]["cachingOptions"] == {"enableCache": True}
    container = spec["deploymentSpec"]["executors"]["exec-request-access"]["container"]
    assert container["image"] == "python:3.12-slim"
    script = "\n".join(container["command"])
    assert f"'weirkey=={version('weirkey')}'" in script
    assert "from weirkey.cli import app" in script
    secret = platform["platforms"]["kubernetes"]["deploymentSpec"]["executors"]
    env = secret["exec-request-access"]["secretAsEnv"][0]
    assert env["secretName"] == "weirkey"


def test_local_runner_task_is_returned_as_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from kfp.dsl.pipeline_task import TaskState

    class Ran:
        state = TaskState.FINAL

        def set_caching_options(self, enable_caching: bool) -> None:
            raise AssertionError("KFP refuses this on a task that already ran")

    task = Ran()
    monkeypatch.setattr(kubeflow, "_component", lambda *a, **k: task)
    assert kubeflow.request_access(text="x") is task


def test_vertex_component_reads_the_token_from_secret_manager(tmp_path: Path) -> None:
    from weirkey import vertex

    @dsl.pipeline
    def on_vertex() -> None:
        gpus = vertex.request_access(text="scale the GPU pool", system="ml-prod")
        gpus.set_env_variable("WEIRKEY_TOKEN_SECRET", "projects/p/secrets/weirkey-token")

    out = tmp_path / "pipeline.yaml"
    compiler.Compiler().compile(on_vertex, str(out))
    (spec,) = yaml.safe_load_all(out.read_text())  # no Kubernetes platform config
    assert spec["root"]["dag"]["tasks"]["request-access"]["cachingOptions"] == {}
    container = spec["deploymentSpec"]["executors"]["exec-request-access"]["container"]
    assert f"'weirkey[gcp]=={version('weirkey')}'" in "\n".join(container["command"])
    assert container["env"] == [
        {"name": "WEIRKEY_TOKEN_SECRET", "value": "projects/p/secrets/weirkey-token"}
    ]
