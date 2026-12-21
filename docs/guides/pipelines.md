# Pipelines and ML workflows

## Argo Workflows

[`weirkey-request-access`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/argo-workflows/weirkey-request-access.yaml) is a
WorkflowTemplate whose step asks Weirkey for access mid-workflow and waits for the decision:

```yaml
- name: gpus
  templateRef: { name: weirkey-request-access, template: request-access }
  arguments:
    parameters:
      - { name: text, value: scale the GPU pool for training }
      - { name: system, value: "{{workflow.parameters.weirkey-system-id}}" }
      - { name: action, value: kubernetes.scale }
      - { name: resources, value: deployment/gpu-pool }
      - { name: params, value: '{"replicas": 8}' }
      - { name: execute, value: "true" }
```

The step fails unless the request is approved (or completed, with `execute: "true"`), and
cancels it if no one decides within `timeout` seconds or the workflow is stopped. Its outputs
are only `request-id` and `status`, never a credential. The Secret `weirkey` holds the URL
(`url`) and the workflow's token (`token`). The step installs `weirkey` from PyPI; set
`weirkey-package` to a mirror's requirement, or to empty with an image that already has it.
Full workflow: [examples/argo-workflows](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/argo-workflows/training.yaml).

## Airflow

`weirkey.airflow` has an operator that asks Weirkey for access mid-DAG, so a pipeline can get a
GPU pool, a bucket or short-lived access once someone approves it. It works on Apache Airflow
3 and 2.10+, and so on Amazon MWAA, Google Cloud Composer and Astronomer. Install `weirkey` in
the Airflow environment and add a connection `weirkey_default` whose host is the Weirkey URL
and whose password is the DAG's agent token. Example: [examples/airflow](https://github.com/Worked-Fine-In-Dev/weirkey/tree/main/examples/airflow).

```python
from weirkey.airflow import WeirkeyRequestOperator

gpus = WeirkeyRequestOperator(
    task_id="gpus",
    system="{{ var.value.weirkey_ml_prod_system_id }}",
    action="kubernetes.scale",
    scope_resources=["deployment/gpu-pool"],
    scope_params={"replicas": 8},
    justification="nightly training run {{ run_id }}",
)
```

`system` takes the system's ID, kept here in an Airflow Variable. The task waits in the
triggerer, not a worker slot (`deferrable=False` polls from the worker instead). It fails unless
the request is approved, and cancels the request and fails if the approved system, action,
resources or params differ from the ones asked for, or if no one decides within
`decision_timeout` seconds or the task is killed. Clearing the task or marking it failed while
it waits in the triggerer doesn't cancel the request: Airflow stops the wait without running the
task's cleanup. The request stays
pending until someone decides it or it expires, and only this DAG's token can use an approval;
cancel it with `weirkey cancel <id>` to be sure. `execute_change=True` also has Weirkey make
the approved change; only then may you ask in plain language with `text="..."` alone and let
Weirkey propose the scope. Without it, a later task makes the change, so give `system`,
`action` and `scope_resources` for that change. The task returns only the request's id and
status, so no credential reaches XCom; a later task can collect one with
`WeirkeyHook().credentials(request_id)`.

## Kubeflow Pipelines

`weirkey.kubeflow.request_access` is a pipeline component that asks Weirkey for access
mid-run and waits for the decision. Install `kfp` and `kfp-kubernetes` beside `weirkey` where
you compile pipelines:

```python
gpus = request_access(
    text="scale the GPU pool for training",
    system=weirkey_system_id,
    action="kubernetes.scale",
    resources=["deployment/gpu-pool"],
    params={"replicas": 8},
    execute=True,
)
kubernetes.use_secret_as_env(gpus, "weirkey", {"url": "WEIRKEY_API_URL", "token": "WEIRKEY_TOKEN"})
train().after(gpus)
```

The step fails unless the request is approved (or completed, with `execute=True`), and
cancels it if no one decides within `timeout_seconds`. Its output is only the request ID, so
no credential is stored as a pipeline artifact. The step is never cached, so every run asks
again. Give `params` literal values: KFP turns a pipeline parameter inside it into text. The
step installs the same `weirkey` version
from PyPI. Full pipeline:
[examples/kubeflow](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/kubeflow/training_pipeline.py).

## Databricks Workflows

A Databricks job task can ask Weirkey for access mid-run, for example for a bigger GPU pool, and
wait for the decision. Run it as a Python wheel task with package `weirkey` and entry point
`request_access`, and install `weirkey[databricks]` in the task's environment. Its parameters
are `weirkey gate`'s, plus `--secret-scope`. It needs Python 3.12: serverless environment 5 or
later, or Databricks Runtime 16.0 or later.

```yaml
python_wheel_task:
  package_name: weirkey
  entry_point: request_access
  parameters: [--secret-scope=weirkey, --system=<system id>, --action=kubernetes.scale,
    --resource=deployment/gpu-pool, --param=replicas=8, --execute, --, scale the GPU pool]
```

The task reads Weirkey's `url` and `token` from that secret scope, so they're never in the job's
settings. Only the job's run-as identity should be able to read the scope. The task fails unless
the request is approved (or completed, with `--execute`), so later tasks run only after that. It
cancels the request if no one decides within `--timeout` seconds, so set the task's own timeout
higher. It logs only the request's ID, status, system, scope and policy result. Full bundle:
[examples/databricks](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/databricks/databricks.yml).

## Azure ML pipelines

A pipeline step can ask Weirkey for access (say, a bigger GPU pool) and wait for the decision.
`examples/azureml/request_access.yml` is a command component that runs
`python -m weirkey.pipeline_step`: it fails unless the request is approved (or done, with
`execute: true`), cancels a request still undecided after `timeout`, and writes the request's id,
status, scope and policy result to its `approval` output. Give that output to the next step as
an input so it runs only after approval; see `examples/azureml/pipeline.yml`.

- **Token:** set `WEIRKEY_TOKEN_SECRET` to a Key Vault secret URL and grant the compute's managed
  identity Key Vault Secrets User on it. The token never appears in the pipeline.
- **Timeout:** set the step's `limits.timeout` above the Weirkey `timeout`, so Weirkey cancels
  the request before Azure ML stops the step.
- **Inputs** are pasted into the command inside single quotes, so they can't contain `'`.

## SageMaker pipelines

From Python, `weirkey.pipeline_step.request_access(...)` does the same as the Azure ML step and
raises `AccessNotGranted` unless the request is approved (or done, with `execute=True`). In a
SageMaker `@step`, that fails the step, so steps that take its result never run.
`examples/sagemaker/pipeline.py` asks for more GPUs, then trains.

- **Token:** set `WEIRKEY_TOKEN_SECRET` to a Secrets Manager ARN, install `weirkey[aws]`, and
  grant the step's execution role `secretsmanager:GetSecretValue` on it.
- **Python:** SageMaker's default images stop at Python 3.10, so set `image_uri` to an image
  with Python 3.12, the same version you build the pipeline with.
- **Timeout:** set `max_runtime_in_seconds` above the Weirkey `timeout`.

## Dagster and Prefect

`weirkey.dagster.request_access` and `weirkey.prefect.request_access` take the same arguments
as the [SageMaker step](#sagemaker-pipelines) and fail unless the request is approved (or done,
with `execute=True`). A request still undecided after `timeout` is cancelled.

- **Dagster:** call it at the start of the asset or op that needs the access, so materializing
  that asset alone still asks. It raises `dagster.Failure` without retries, and cancels the
  request if the run is terminated. Install `dagster` beside `weirkey`; Dagster needs
  watchdog<7, so it can't share an environment with Google ADK.
  [examples/dagster](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/dagster/definitions.py)
- **Prefect:** a task that is never cached or retried. Prefect pins an older FastAPI than the
  Weirkey server, so install `prefect` beside `weirkey` instead of in the server's environment.
  Cancelling the flow run kills its process, so a pending request stays pending until someone
  decides or it expires. [examples/prefect](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/prefect/flow.py)
- **Token:** set `WEIRKEY_API_URL` and `WEIRKEY_TOKEN`, or `WEIRKEY_TOKEN_SECRET` with the
  matching cloud extra, on the code location or work pool.

## Vertex AI Pipelines

`weirkey.vertex.request_access` is the [Kubeflow component](#kubeflow-pipelines) for Vertex AI.
It installs `weirkey[gcp]`, so the step reads the Weirkey token from Secret Manager as the
pipeline job's service account. Vertex AI can't mount Kubernetes Secrets, so pass the secret's
name, not the token:

```python
gpus = request_access(text="scale the GPU pool for training", system=weirkey_system_id, ...)
gpus.set_env_variable("WEIRKEY_API_URL", "https://weirkey.example.com")
gpus.set_env_variable("WEIRKEY_TOKEN_SECRET", "projects/my-project/secrets/weirkey-token")
train().after(gpus)
```

Submit the job with `service_account=` set to an account that has
`roles/secretmanager.secretAccessor` on that secret. Full pipeline:
[examples/vertex](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/vertex/training_pipeline.py).
