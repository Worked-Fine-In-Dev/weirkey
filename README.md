# Weirkey

Self-service control layer for AI agents and developers. People and agents ask for
infrastructure access or actions in plain language; AI scopes the request, deterministic
policy decides, a human approves when needed, and every step lands in a tamper-evident
evidence log.

> Status: 0.1 MVP. The API, OPA policy, AI intake, approvals (API, CLI, Slack), the Kubernetes
> executor, the evidence log, the Python SDK, the MCP server, Docker Compose and the Helm chart
> work today. See [Roadmap](#roadmap).

## How a request flows

```
ask (text) ──► scope ──► policy decision ──► approval (if required) ──► approved ──► executed / credentials ──► revoked
   │             │              │                     │                     │             │              │
   └─────────────┴──────────────┴─────────────── evidence log (hash-chained) ┴─────────────┴──────────────┘
```

| Status             | Meaning                                                      |
|--------------------|--------------------------------------------------------------|
| `submitted`        | Text received, no scope yet (AI intake could not scope it)   |
| `scoped`           | Precise scope set: system, action, resources, duration       |
| `pending_approval` | Policy says a human must approve                             |
| `approved`         | Granted until `expires_at`                                   |
| `denied`           | Policy or approver said no                                   |
| `expired`          | Approval window elapsed                                      |
| `cancelled`        | Withdrawn by requester or admin                              |
| `executing`        | Weirkey is making the change, or credentials are live until `expires_at` |
| `completed`        | Change made, or the access window ended and credentials were revoked |
| `failed`           | The target system refused the change or the credentials      |

Guardrails built into the core:

- **AI proposes, policy decides.** AI proposals and policy decisions are stored in separate
  tables and separate evidence events.
- **Segregation of duties.** Only humans an admin made approvers (`is_approver`) or admins can
  approve. The requester, the human an agent acts for, and an agent's owner cannot approve.
  Agents cannot approve at all.
- **Agents are first-class actors.** Every agent has a human owner and is recorded as acting
  on that owner's behalf.
- **Request text is untrusted.** It is stored verbatim and never used as policy input. Only
  the scope it is turned into reaches policy, tagged `scope_source: "ai" | "requester"`.
- **Tamper-evident evidence.** Each event's HMAC-SHA256, keyed with `WEIRKEY_EVIDENCE_KEY`,
  covers the previous event's hash; `GET /v1/evidence/verify` re-walks the chain. Keep the key
  outside the database: anyone holding both can rewrite the log undetected.

## AI intake

A request with `text` but no `scope` goes to the proposer, which picks one registered system
(or only `system_id`, if given) and proposes the narrowest action, resources, and duration.
The proposal is stored as an AI proposal with its own `ai.proposed` evidence event, then goes
through policy like any other scope. If the proposer can't produce a valid scope (unclear text,
unknown system, duration over the cap, model unreachable), the request stays `submitted`, an
`ai.unscoped` event records why, and someone can set the scope with `POST /v1/requests/{id}/scope`.

- **Built-in rules** (default): no LLM; understands restarts, scaling, and logs for a named
  deployment, e.g. "restart the payments pods in staging for 2 hours".
- **LLM**: set `WEIRKEY_LLM_URL` to any OpenAI-compatible `/v1` base URL. The prompt marks the
  request text as untrusted, and replies are validated against the system list and scope schema.

## Python SDK

`pip install weirkey` gives agents and scripts a client with only `httpx` as a dependency
(plus `typer` for the CLI). It reads `WEIRKEY_API_URL` and `WEIRKEY_TOKEN` like the CLI.

In a cloud job (SageMaker, Vertex AI, Azure ML, Lambda, Cloud Run, ...), set
`WEIRKEY_TOKEN_SECRET` instead of `WEIRKEY_TOKEN`. The job's own cloud identity then reads the
token from the cloud's secret manager, so it never appears in the job's definition or logs:

| Secret manager | `WEIRKEY_TOKEN_SECRET` | Install | The job's identity needs |
|---|---|---|---|
| AWS Secrets Manager | `arn:aws:secretsmanager:<region>:<account>:secret:<name>` | `weirkey[aws]` | `secretsmanager:GetSecretValue` on that secret |
| Google Secret Manager | `projects/<project>/secrets/<name>[/versions/<v>]` (default `latest`) | `weirkey[gcp]` | `roles/secretmanager.secretAccessor` on that secret |
| Azure Key Vault | `https://<vault>.vault.azure.net/secrets/<name>[/<version>]` | `weirkey[azure]` | Key Vault Secrets User, or a `get` secret access policy |

On Azure, `DefaultAzureCredential` picks the identity; set `AZURE_TOKEN_CREDENTIALS=ManagedIdentityCredential`
to use only the compute's managed identity. `WEIRKEY_TOKEN` wins if both are set.

```python
from weirkey import Client, WeirkeyError, scope

with Client() as wk:
    req = wk.request("restart the payments pods in staging", wait=True, timeout=600)
    if req["status"] == "approved":
        wk.execute(req["id"])  # Weirkey restarts it; for log access use wk.credentials(id)
    # or give the scope yourself:
    wk.request(
        system=sys_id, scope=scope("kubernetes.scale", ["deployment/web"], params={"replicas": 3})
    )
```

`wait=True` polls until the request leaves `pending_approval`; it returns `approved`,
`denied`, `cancelled` or `expired`, or raises `TimeoutError`. A request the AI couldn't scope
stays `submitted`. API errors raise `WeirkeyError` with the HTTP `status_code`.

## Argo Workflows

[`weirkey-request-access`](examples/argo-workflows/weirkey-request-access.yaml) is a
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
Full workflow: [examples/argo-workflows](examples/argo-workflows/training.yaml).

## Airflow

`weirkey.airflow` has an operator that asks Weirkey for access mid-DAG, so a pipeline can get a
GPU pool, a bucket or short-lived access once someone approves it. It works on Apache Airflow
3 and 2.10+, and so on Amazon MWAA, Google Cloud Composer and Astronomer. Install `weirkey` in
the Airflow environment and add a connection `weirkey_default` whose host is the Weirkey URL
and whose password is the DAG's agent token. Example: [examples/airflow](examples/airflow).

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

`system` takes the system's ID, kept here in an Airflow Variable. Or ask in plain language
with `text="..."`. The task waits in the triggerer, not a worker slot
(`deferrable=False` polls from the worker instead). It fails unless the request is approved,
and cancels the request if no one decides within `decision_timeout` seconds or the task is
killed. Clearing the task or marking it failed while it waits in the triggerer doesn't cancel
the request: Airflow stops the wait without running the task's cleanup. The request stays
pending until someone decides it or it expires, and only this DAG's token can use an approval;
cancel it with `weirkey cancel <id>` to be sure. `execute_change=True` also has Weirkey make the approved change. The task returns only
the request's id and status, so no credential reaches XCom; a later task can collect one with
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
[examples/kubeflow](examples/kubeflow/training_pipeline.py).

## TypeScript SDK

`npm install weirkey` gives the same client to TypeScript and JavaScript, with no dependencies
(Node.js 22+, Deno, Bun). See [sdk-typescript](sdk-typescript/README.md).

```ts
import { Client } from "weirkey";

const wk = new Client(); // WEIRKEY_API_URL and WEIRKEY_TOKEN
const req = await wk.request("restart the payments pods in staging", { wait: true });
if (req.status === "approved") await wk.execute(req.id);
```

## MCP server

`weirkey mcp` (install `weirkey[mcp]`) runs an MCP server on stdio, so agents in Claude,
Cursor and other MCP clients can ask for access with no code. Setup: [examples/mcp](examples/mcp).
It's listed in the [MCP Registry](https://registry.modelcontextprotocol.io) as
`io.github.Worked-Fine-In-Dev/weirkey`.

| Tool | What it does |
|---|---|
| `request_access` | Ask in plain language; optionally wait up to 10 min for a human's decision |
| `check_request` | Status, policy reasons and approvals; can also wait |
| `execute_change` | Weirkey makes an approved restart or scale itself and returns what changed |
| `get_credentials` | For read access such as logs: writes the kubeconfig to a mode-600 file under `~/.weirkey/credentials` and returns its path, so the token never enters the model's context |
| `cancel_request` | Revoke access when done |
| `list_my_requests`, `list_systems` | Look things up |

There is no approve tool. Give the agent an agent token, which the API never lets approve.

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
[examples/databricks](examples/databricks/databricks.yml).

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
  [examples/dagster](examples/dagster/definitions.py)
- **Prefect:** a task that is never cached or retried. Prefect pins an older FastAPI than the
  Weirkey server, so install `prefect` beside `weirkey` instead of in the server's environment.
  Cancelling the flow run kills its process, so a pending request stays pending until someone
  decides or it expires. [examples/prefect](examples/prefect/flow.py)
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
[examples/vertex](examples/vertex/training_pipeline.py).

## LangChain tools

`pip install 'weirkey[langchain]'` gives LangChain and LangGraph agents the same tools as the
MCP server. Setup: [examples/langchain](examples/langchain).

```python
from langchain.agents import create_agent
from weirkey.langchain_tools import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = create_agent(model, tools=weirkey_tools(), system_prompt=WEIRKEY_INSTRUCTIONS)
```

## OpenAI Agents SDK tools

`pip install 'weirkey[openai-agents]'` gives OpenAI Agents SDK agents the same tools as the
MCP server. Example: [examples/openai-agents](examples/openai-agents/agent.py).

```python
from agents import Agent
from weirkey.openai_agents import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = Agent(name="ops", instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())
```

Weirkey API errors, such as a denied request, come back to the model as the tool result; other
errors get the SDK's generic message. `get_credentials` returns only the kubeconfig's path.

## Microsoft Agent Framework tools

`pip install 'weirkey[agent-framework]'` gives Microsoft Agent Framework agents the same tools as
the MCP server. Example: [examples/agent-framework](examples/agent-framework/agent.py).

```python
from agent_framework import Agent
from weirkey.agent_framework import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = Agent(client, instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())
```

Weirkey API errors, such as a denied request, come back to the model as the tool result; other
errors get the framework's generic message. `get_credentials` returns only the kubeconfig's path.

## Google ADK tools

`pip install 'weirkey[google-adk]'` gives Google Agent Development Kit agents the same tools as
the MCP server. Example: [examples/google-adk](examples/google-adk/agent.py).

```python
from google.adk.agents import LlmAgent
from weirkey.google_adk import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = LlmAgent(name="ops", model=..., instruction=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())
```

Weirkey API errors, such as a denied request, come back to the model as `{"error": ...}`; other
errors stop the run, as ADK does for any tool. `get_credentials` returns only the kubeconfig's
path. The tools wait in a thread, so a long wait doesn't block other agents on the event loop.

## CrewAI tools

`pip install weirkey crewai` gives CrewAI agents the same tools as the MCP server. Example:
[examples/crewai](examples/crewai/crew.py).

```python
from crewai import Agent
from weirkey.crewai import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = Agent(role="ops", goal=..., backstory=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())
```

Weirkey API errors, such as a denied request, come back to the model as the tool result; other
errors are handled as CrewAI handles any tool error. `get_credentials` returns only the
kubeconfig's path. CrewAI requires `mcp<2`, so install it apart from `weirkey[mcp]`.

## LlamaIndex tools

`pip install 'weirkey[llama-index]'` gives LlamaIndex agents the same tools as the MCP server.
Example: [examples/llama-index](examples/llama-index/agent.py).

```python
from llama_index.core.agent.workflow import FunctionAgent
from weirkey.llama_index import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = FunctionAgent(tools=weirkey_tools(), llm=..., system_prompt=WEIRKEY_INSTRUCTIONS)
```

Weirkey API errors, such as a denied request, come back to the model as the tool result; other
errors are handled as LlamaIndex handles any tool error. `get_credentials` returns only the
kubeconfig's path. Async agents run each call in a worker thread, so a long wait doesn't block
the event loop.

## Managed agent platforms

**Amazon Bedrock Agents.** Weirkey runs as an action group in your Lambda function, with handler
`weirkey.bedrock_agents.lambda_handler` and no extra dependencies. Example:
[examples/bedrock-agents](examples/bedrock-agents/deploy.py).

```python
from weirkey.bedrock_agents import function_schema

bedrock_agent.create_agent_action_group(
    agentId=...,
    agentVersion="DRAFT",
    actionGroupName="weirkey",
    actionGroupExecutor={"lambda": function_arn},
    functionSchema=function_schema(),
)
```

- Install `weirkey[aws]` in the function and set `WEIRKEY_TOKEN_SECRET` to the Secrets Manager
  ARN of an agent token; the function's role needs `secretsmanager:GetSecretValue` on it.
- Let only your agent invoke the function: add a resource policy for `bedrock.amazonaws.com`
  with the agent's ARN as `SourceArn`.
- Set the function's timeout to 15 minutes, so a wait of up to 600 seconds finishes.
- `get_credentials` isn't offered, since the kubeconfig would stay inside Lambda. Weirkey API
  errors go back to the model with `REPROMPT`.

**Azure AI Foundry Agent Service.** `pip install 'weirkey[azure-ai-foundry]'`. Foundry prompt
agents call function tools in your app, which runs them and sends back the results. Example:
[examples/azure-ai-foundry](examples/azure-ai-foundry/agent.py).

```python
from weirkey.azure_ai_foundry import (
    WEIRKEY_INSTRUCTIONS,
    call_weirkey_tools,
    weirkey_function_tools,
)

agent = project.agents.create_version(
    agent_name="ops",
    definition=PromptAgentDefinition(
        model=..., instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_function_tools()
    ),
)
response = openai.responses.create(input=..., conversation=conversation.id)
while outputs := call_weirkey_tools(response.output):
    response = openai.responses.create(input=outputs, conversation=conversation.id)
```

Calls to your other functions are left for you. `get_credentials` writes the kubeconfig on the
machine running your app and returns only its path. For Foundry hosted agents built with
Microsoft Agent Framework, use the [Agent Framework tools](#microsoft-agent-framework-tools).

**Vertex AI Agent Engine.** Deploy an ADK agent with the [Google ADK tools](#google-adk-tools).
Agent Engine reads the agent token from Secret Manager into `WEIRKEY_TOKEN`, using the agent's
service account, which needs `roles/secretmanager.secretAccessor` on the secret. Leave out
`get_credentials`, since the kubeconfig would stay inside Agent Engine. Example:
[examples/vertex-agent-engine](examples/vertex-agent-engine/deploy.py).

```python
agent_engines.create(
    agent_engines.AdkApp(agent=agent),
    requirements=["weirkey[google-adk]", "google-cloud-aiplatform[agent_engines,adk]"],
    env_vars={"WEIRKEY_API_URL": ..., "WEIRKEY_TOKEN": SecretRef(secret=..., version="latest")},
    service_account=...,
)
```

## CLI

`uv sync` installs a `weirkey` command that talks to the API. Set `WEIRKEY_API_URL` (default
`http://localhost:8000`) and `WEIRKEY_TOKEN`; add `--json` to any command for raw output.

```bash
weirkey ask "restart the payments pods in staging for 2 hours"   # AI proposes the scope
weirkey ask "scale checkout" --system $SYS --action kubernetes.scale \
  --resource deployment/checkout --param replicas=3                # or give it yourself
weirkey scope $REQ --system $SYS --action kubernetes.rollout_restart --resource deployment/payments
weirkey list --status pending_approval
weirkey approve $REQ --comment "ok"     # or: deny, cancel, show
weirkey gate "deploy web" --system $SYS --action kubernetes.rollout_restart \
  --resource deployment/web --timeout 1800   # for CI: wait, exit 0 only if approved
weirkey evidence --request $REQ && weirkey verify
weirkey systems add staging-cluster --kind kubernetes --environment staging   # admin
weirkey actors add lead --approver --external-id slack:U0123ABCD              # admin
weirkey actors update $ID --disable      # admin; also: --approver, --external-id, --unlink, revoke-tokens
weirkey token rotate                     # replace your tokens with one only you know
```

## GitHub Action

`actions/gate` makes a workflow ask Weirkey before it changes anything. The step submits a
request, waits for policy or a human to decide, and passes only if the request is approved. A
denial fails the step. If nobody decides within `timeout` seconds, or the job is cancelled, the
request is cancelled too, so a late approval can't grant access to a pipeline that has stopped.

```yaml
- uses: Worked-Fine-In-Dev/weirkey/actions/gate@v0.1.0   # pin a commit SHA in production
  with:
    api-url: https://weirkey.example.com
    token: ${{ secrets.WEIRKEY_TOKEN }}
    request: Deploy web ${{ github.sha }} to production
    system: ${{ vars.WEIRKEY_PROD_SYSTEM }}
    action: kubernetes.rollout_restart
    resources: |
      deployment/web
    timeout: "1800"          # default 3600
    # execute: "true"        # have Weirkey make the change; pass once it has
```

Leave out `system`, `action` and `resources` to let Weirkey propose the scope from `request`. The
default justification links to the workflow run. Outputs are `request-id` and `status`, and the
decision goes in the job summary. Any other CI system can run the same check with the CLI:
`weirkey gate "deploy web" --system $SYS --action ... --resource ... --timeout 1800`, which
exits 0 only when the request is approved.

## Slack

Weirkey posts a card with Approve and Deny buttons to a channel whenever a request needs a
human, and the `/weirkey` slash command lets people ask in plain language from Slack.

1. Create a Slack app with the `chat:write` bot scope and invite it to the approvals channel.
2. Point **Interactivity** at `https://<weirkey>/v1/slack/interactions` and a `/weirkey` slash
   command at `https://<weirkey>/v1/slack/commands`.
3. Set `WEIRKEY_SLACK_SIGNING_SECRET`, `WEIRKEY_SLACK_BOT_TOKEN` and
   `WEIRKEY_SLACK_APPROVAL_CHANNEL` (channel ID).
4. Link each person to their existing actor, never a second one:
   `weirkey actors update <id> --external-id slack:<Slack user ID>`.

Every callback must carry a valid Slack signature less than five minutes old. Button clicks go
through the same checks as the API: unknown Slack users, non-approvers and agents can't approve,
and requesters can't approve their own requests. Approvals record `"via": "slack"` in the evidence
log. Request text in cards is escaped, so it can't mention `@channel` or hide links. If a scope is
too long to show in full, the card offers only Deny; review and approve it from the CLI. If Slack is down, the
request still goes through and approvers can use the CLI or API. A card isn't updated when
someone decides through the CLI or API instead; clicking it afterwards says the request is no
longer pending.

## Backstage

The [Backstage plugin](backstage-plugin/README.md) lets people ask and approve from Backstage,
each as themselves. Set `WEIRKEY_BACKSTAGE_AUTH_URL` to your Backstage auth backend (for example
`https://backstage.example.com/api/auth`), proxy `/weirkey` to Weirkey with
`credentials: forward`, and link each person:
`weirkey actors update <id> --external-id backstage:user:default/jane`. Weirkey verifies every
Backstage user token against Backstage's published signing keys, and only linked, enabled human
actors can sign in this way. The same approval rules apply as for API tokens.

## Signing in with Okta, Entra ID or Google (OIDC)

People can sign in with your identity provider instead of using an API token:

```bash
weirkey login     # prints a URL and a code; sign in from any browser
weirkey whoami
weirkey logout
```

Set `WEIRKEY_OIDC_ISSUER` and `WEIRKEY_OIDC_CLIENT_ID` on the server, then link each person to
the value of their `sub` claim: `weirkey actors update <id> --external-id oidc:00u1abcd`. If
nobody is linked yet, `weirkey login` prints the command to run.

| Provider | Issuer | Client setup |
|---|---|---|
| Okta | `https://<org>.okta.com/oauth2/default` | Native app with the Device Authorization and Refresh Token grants |
| Entra ID | `https://login.microsoftonline.com/<tenant-id>/v2.0` | App registration with "Allow public client flows" on |
| Google | `https://accounts.google.com` | OAuth client of type "TVs and Limited Input devices"; pass its secret with `weirkey login --client-secret` (Google treats it as public) |

How it's secured:
- Weirkey verifies every ID token against the signing keys your provider publishes. It checks
  the issuer, the audience (your client ID), expiry and issue time, and accepts only asymmetric
  signatures, never `none` or shared-secret ones. It reads the keys before touching the database.
- Only linked, enabled human actors can sign in this way. Agents always use API tokens, and the
  same approval rules apply, so nobody can approve their own request.
- An ID token can't create or rotate API tokens.
- `weirkey login` saves the token, readable only by you, in `~/.weirkey/login.json`, and sends
  it only to the Weirkey server you signed in to, over https (plain http only to localhost). It
  refreshes the token when it expires. `WEIRKEY_TOKEN` takes precedence when set.
- Only the CLI uses this sign-in. The Python SDK, the MCP server and agent integrations need an
  explicit `WEIRKEY_TOKEN`, so an agent started by a signed-in person never acts as them.
- To link people by email instead, set `WEIRKEY_OIDC_USER_CLAIM=email`. Weirkey then accepts
  only tokens whose `email_verified` is true, which rules out Entra ID. Prefer `sub`: some
  providers let users change their email. On Entra ID, `WEIRKEY_OIDC_USER_CLAIM=oid` links
  people by their object ID. Weirkey refuses to start with any other claim, such as
  `preferred_username`, because users can often change it and sign in as a colleague.
- The issuer and its signing-key URL must be `https://`.

## Kubernetes executor

Once a request on a `kubernetes` system is `approved`, the requester (or the agent, or the human
it acts for) carries it out. Restarts and scaling are done by Weirkey itself, exactly as approved,
and no credentials are handed out:

```bash
weirkey execute $REQ              # restarts payments; the request is then completed
```

Kubernetes RBAC can't limit a deployment patch to the restart annotation or a replica count, so
a token for these would let its holder change the image, command or anything else in the
deployment. Weirkey makes only the approved change and records it (`action.executed`):

| Action                       | Resources           | Params              | Weirkey does                                       |
|------------------------------|---------------------|---------------------|----------------------------------------------------|
| `kubernetes.rollout_restart` | `deployment/<name>` |                     | sets `kubectl.kubernetes.io/restartedAt`, like `kubectl rollout restart` |
| `kubernetes.scale`           | `deployment/<name>` | `replicas` (needed) | sets the replica count; policy can cap it via `input.request.scope.params.replicas` |

Cancelling a request while it changes several deployments stops it before the next one: the
evidence records which were changed (`deployments`) and which were left (`not_started`).

Read access gets a short-lived credential instead:

```bash
weirkey credentials $REQ          # writes ./weirkey-<id>.kubeconfig (mode 600), shown once
export KUBECONFIG=./weirkey-<id>.kubeconfig
kubectl logs deployment/payments
```

For each such request Weirkey creates a Role and RoleBinding named `weirkey-<request id>` in the
target namespace and a ServiceAccount of that name in the access namespace (below), then issues
a bound token (TokenRequest API) that expires with the approval. The Role names only the
requested objects:

| Action                 | Resources                         | Allows                                                                    |
|------------------------|-----------------------------------|---------------------------------------------------------------------------|
| `kubernetes.pods.logs` | `deployment/<name>`, `pod/<name>` | `get` on those pods and their logs (a deployment's pods are resolved at issue time) |

Other actions and kinds are refused. When the request is cancelled or `expires_at` passes, a
background sweeper deletes all three objects, so access stops at once and the token stops
authenticating shortly after. The kubeconfig is never stored; the request keeps only what was
created, and the evidence log records the status changes, `credential.issued`, and
`credential.revoked`.

Each system's `config` picks the cluster and namespace:

```json
{"context": "kind-weirkey", "namespace": "apps", "namespaces": ["apps", "shop"]}
```

`context` selects a context in `WEIRKEY_KUBECONFIG` (or `~/.kube/config`); `"in_cluster": true`
uses the pod's ServiceAccount instead. Requests run in `namespace` (default `default`); a
request may pick another with `params.namespace` only if it is listed in `namespaces`. Policy
judges a request by its system, so give production namespaces their own production system.

Request ServiceAccounts go in the system's `access_namespace`, or for `in_cluster` systems in
`WEIRKEY_KUBERNETES_ACCESS_NAMESPACE` (the Helm chart sets it), else in the target namespace.
Use a namespace that holds nothing else: whoever may create `serviceaccounts/token` in a
namespace can act as any ServiceAccount there, so Weirkey should hold that right only in its
access namespace. Weirkey's own identity needs, in the target namespaces, to get and patch
deployments, get and patch `deployments/scale`, create and delete Roles and RoleBindings, and get
and list pods, `pods/log` and ReplicaSets; in the access namespace, to create and delete
ServiceAccounts and create `serviceaccounts/token`.

## Terraform executor

Weirkey doesn't run Terraform. Approved requests on a `terraform` system are handed to the
runner you already use, which keeps the state, the locks and the cloud credentials. Weirkey
holds only a runner token, and no credential goes to the requester, so `weirkey credentials`
is refused; use `weirkey execute`:

```bash
weirkey ask "terraform apply aws_s3_bucket.logs in staging-infra"   # then a human approves
weirkey execute $REQ
```

| Action              | Weirkey has the runner                                              |
|---------------------|---------------------------------------------------------------------|
| `terraform.plan`    | plan the resources and records the changes; never applies           |
| `terraform.apply`   | apply creates and updates; a plan with any delete or replace is discarded |
| `terraform.destroy` | destroy only those resources                                        |

Resources are Terraform resource addresses such as `aws_instance.web`,
`aws_instance.web["a"]` or `module.app.aws_s3_bucket.logs`; a module address covers the
resources inside it. Data sources and wildcards are refused.

Weirkey starts a run that targets the approved addresses and waits for its plan. Targeting also
plans the dependencies of a target, so Weirkey checks every planned change: it must be to an
approved address and of a kind the action allows. Only then does Weirkey confirm the apply;
otherwise it discards the run, and the error lists what was wrong. The plan must be ready
within the request's window, or Weirkey cancels the run. Once confirmed, the apply belongs to
the runner: Weirkey never cancels it, and records its outcome if it finishes within the window
(plus 5 minutes), or `"status": "applying"` and the run's URL otherwise. The evidence log
records `action.executed` with the run, its URL and the planned changes.

Each system's `config` picks the runner and the workspace. A request may pick another
workspace with `params.workspace` only if it is listed in `workspaces`. Policy judges a request
by its system, so give production workspaces their own production system. The starter policy
lets `terraform.plan` through on non-production systems and sends apply and destroy for
approval.

### HCP Terraform and Terraform Enterprise

```json
{"runner": "hcp-terraform", "organization": "acme", "workspace": "staging", "workspaces": ["staging", "qa"]}
```

Set `WEIRKEY_HCP_TERRAFORM_TOKEN` to a team token that can queue and apply runs in those
workspaces and has admin access to them, which reading the JSON plan needs. For Terraform
Enterprise, also set `WEIRKEY_HCP_TERRAFORM_ADDRESS` to its URL. The workspace's own settings
still apply: Weirkey creates runs with auto-apply off, and a run held by a failed policy check
is discarded rather than overridden.

### Spacelift

```json
{"runner": "spacelift", "workspace": "payments-staging", "workspaces": ["payments-staging", "payments-qa"]}
```

`workspace` is a stack ID. Set `WEIRKEY_SPACELIFT_ENDPOINT` (for example
`https://acme.app.spacelift.io`), `WEIRKEY_SPACELIFT_API_KEY_ID` and
`WEIRKEY_SPACELIFT_API_KEY_SECRET` to a secret-based API key with write access to those stacks.

Spacelift can't start a targeted run, so Weirkey starts a tracked run, waits for its plan, then
replans it with only the approved addresses. Targeted replans need Spacelift's Business plan
or above. Stacks must have autodeploy off, or Spacelift would apply the full plan before
Weirkey checks it; Weirkey refuses autodeploy stacks. `terraform.plan` starts a proposed run
instead, which can't be applied and never triggers dependent stacks. It plans the whole stack,
so Weirkey records only the approved addresses' changes and a count of the others. Spacelift has no targeted destroy either: on Spacelift,
`terraform.destroy` applies the deletion of resources already removed from the stack's code,
and fails if the targeted plan does anything else. A run that an approval policy keeps from
being confirmed is discarded.

### Atlantis

```json
{"runner": "atlantis", "repository": "acme/infra", "ref": "main", "vcs": "Github", "workspace": "payments"}
```

`workspace` is an Atlantis project name and `vcs` is Atlantis's name for the host (`Github`,
`Gitlab`, `BitbucketCloud`, `BitbucketServer`, `AzureDevops` or `Gitea`). Set
`WEIRKEY_ATLANTIS_URL`, `WEIRKEY_ATLANTIS_TOKEN` (Atlantis's `--api-secret`) and
`WEIRKEY_RUNNER_TOKEN` (a random string of 32 or more characters).

Atlantis's API can't target resources or show a plan before applying, so the project runs
Weirkey's step instead of Terraform's. Install `weirkey` on the Atlantis server, give it
`WEIRKEY_API_URL` and `WEIRKEY_RUNNER_TOKEN`, and set the workflow in the server-side repo
config, without letting repos override it:

```yaml
repos:
  - id: github.com/acme/infra
    workflow: weirkey
workflows:
  weirkey:
    plan:
      steps: [init, {run: weirkey terraform plan}]
    apply:
      steps: [{run: weirkey terraform apply}]
```

`weirkey terraform plan` plans only the approved addresses and sends the planned actions (not
their values) to Weirkey, which checks them. `weirkey terraform apply` applies that saved plan
only if Weirkey accepted it, the window is still open, and the commit hasn't changed, then
reports the outcome. Like Atlantis's own steps, the step runs in the project's Terraform
workspace, adds `env/<workspace>.tfvars` when it exists, and runs the Terraform or OpenTofu
version Atlantis set for the project (set `WEIRKEY_TERRAFORM` to override). Weirkey asks Atlantis to plan first and asks it to apply only after its
step accepted a plan, so a project on another workflow never applies. Only Atlantis's run for
Weirkey's API call can claim a Weirkey run: the step sends `PULL_NUM`, and a pull request's
plan (a positive number) can't take it over, even from the branch in `ref`; nor can a fork.
Only the step that started an apply can report how it ended. Plans and applies that Weirkey
didn't start fail at the Weirkey step, so change these projects through Weirkey only. One
request runs per project at a time. Atlantis marks its API experimental.

The step keeps `WEIRKEY_RUNNER_TOKEN` out of the environment it gives Terraform, so providers,
modules and `external` programs can't read it. The token is still shared by every Atlantis
server and CI pipeline, so anyone who has it can claim an open run whose ID (or Atlantis
project) they know and report a plan for it or fail it before its apply starts. Keep it out of
any environment that untrusted code shares, such as Atlantis's own `init` step with
`--checkout-strategy=merge`.

### GitHub Actions

```json
{"runner": "github-actions", "repository": "acme/infra", "ref": "main", "workspace": "live/payments"}
```

`workspace` is the directory of the Terraform configuration in the repository. Set
`WEIRKEY_GITHUB_ACTIONS_TOKEN` to a token that can dispatch and cancel workflow runs in that
repository (a fine-grained token or GitHub App with Actions write access), and
`WEIRKEY_RUNNER_TOKEN`. `WEIRKEY_GITHUB_API_URL` points at GitHub Enterprise Server.

Weirkey dispatches the workflow in `config.workflow` (default `weirkey.yml`) on `ref` with the
inputs `weirkey_run` and `workspace`. The workflow runs `terraform init`, then the
`actions/terraform` step, which plans only the approved addresses, has Weirkey check the plan,
and applies it only if Weirkey accepts it. Start from
[`examples/github-actions/weirkey.yml`](examples/github-actions/weirkey.yml). Put
`WEIRKEY_RUNNER_TOKEN` and the cloud credentials in a GitHub environment whose deployment
branches are limited to `ref`: the step reports its branch, but only the environment stops a
workflow on another branch from using the token. A pipeline that hasn't reported a plan
within the window, or hasn't started its apply, is cancelled. One request runs per directory
at a time.

### GitLab CI

```json
{"runner": "gitlab-ci", "repository": "acme/platform/infra", "ref": "main", "workspace": "live/payments"}
```

`repository` is the project path and `workspace` the directory of the configuration. Set
`WEIRKEY_GITLAB_TOKEN` to a project or group access token with the `api` scope and a role that
may run pipelines on `ref`, and `WEIRKEY_RUNNER_TOKEN`; `WEIRKEY_GITLAB_URL` points at a
self-managed GitLab.

Weirkey starts a pipeline on `ref` with the pipeline inputs `weirkey_run` and `workspace`
(GitLab 17.10 or later). Its `weirkey` job runs `terraform init`, then `weirkey terraform run`,
which works as on GitHub Actions. Start from
[`examples/gitlab-ci/weirkey.gitlab-ci.yml`](examples/gitlab-ci/weirkey.gitlab-ci.yml) and
commit a `weirkey-requirements.txt` (below). Make
`ref` a protected branch and store `WEIRKEY_RUNNER_TOKEN` and the cloud credentials as
protected, masked variables, so pipelines on other branches and from forks never get them.
GitLab gives protected variables to every protected branch and tag, so make `ref` the
project's only protected ref, or keep the configuration in a project used only by Weirkey. On
GitLab Premium, you can instead scope the variables to the job's `weirkey` environment and
protect that environment so only `ref`'s maintainers can deploy to it.

The job that gets `WEIRKEY_RUNNER_TOKEN` installs the SDK from PyPI, so the example pipelines
install only the exact versions and hashes in a `weirkey-requirements.txt` at the root of the
repository, as wheels and into a fresh venv on every run
(`pip install --require-hashes --only-binary :all: --no-deps`). A new release of the SDK or any
of its dependencies then never runs with the token. Generate the file for an exact Weirkey
release that has `weirkey terraform run`, commit it, and review its diff whenever you change the
release:

```sh
echo 'weirkey==RELEASE_VERSION' |
  uv pip compile --universal --generate-hashes --python-version 3.12 - -o weirkey-requirements.txt
```

### Azure DevOps Pipelines

```json
{"runner": "azure-devops", "organization": "acme", "project": "Platform", "pipeline": 12, "ref": "main", "workspace": "live/payments"}
```

`pipeline` is the numeric ID of the pipeline and `workspace` the directory of the
configuration. Set `WEIRKEY_AZURE_DEVOPS_TOKEN` to a personal access token or a service
principal's Entra token with the Build (Read & execute) scope that may run that pipeline, and
`WEIRKEY_RUNNER_TOKEN`; `WEIRKEY_AZURE_DEVOPS_URL` points at Azure DevOps Server, where
`organization` is the collection.

Weirkey runs the pipeline on `ref` with the runtime parameters `weirkey_run` and `workspace`.
Its job runs `terraform init`, then `weirkey terraform run`, which works as on GitHub Actions.
Start from
[`examples/azure-devops/weirkey.azure-pipelines.yml`](examples/azure-devops/weirkey.azure-pipelines.yml)
and commit `weirkey-requirements.txt` as for GitLab CI.
Keep `WEIRKEY_RUNNER_TOKEN` and the cloud credentials in the `weirkey` variable group and
service connections, and give each a Branch control check that allows only `ref`: anyone who
can edit a pipeline on another branch could otherwise use them. Azure DevOps passes secret
variables to a step only when they are mapped, so map each secret cloud credential in the
step's `env` too, as the template's comments show.

### Jenkins

```json
{"runner": "jenkins", "job": "infra/weirkey", "ref": "main", "workspace": "live/payments"}
```

`job` is the job's full name, with its folders, and `workspace` the directory of the
configuration. Set `WEIRKEY_JENKINS_URL`, and `WEIRKEY_JENKINS_USER` and
`WEIRKEY_JENKINS_TOKEN` to a Jenkins user and its API token with Job/Read, Job/Build and
Job/Cancel on the job, and `WEIRKEY_RUNNER_TOKEN`.

Weirkey builds the job with the parameters `weirkey_run` and `weirkey_workspace`. Its
Jenkinsfile checks out `ref`, runs `terraform init`, then `weirkey terraform run`, which works as
on GitHub Actions. Start from [`examples/jenkins/Jenkinsfile`](examples/jenkins/Jenkinsfile) in
a Pipeline job (not a multibranch one) that reads the Jenkinsfile from `ref` only, and commit
`weirkey-requirements.txt` as for GitLab CI. Keep the
`weirkey-runner-token` credential and the cloud credentials in a folder that holds only this
job, and let only administrators configure the job or replay its builds: either lets someone
run their own script with the credentials.

### Bitbucket Pipelines

```json
{"runner": "bitbucket-pipelines", "repository": "acme/infra", "ref": "main", "workspace": "live/payments"}
```

`repository` is `workspace/repo_slug` and `workspace` the directory of the configuration. Set
`WEIRKEY_BITBUCKET_TOKEN` to a repository, project or workspace access token with the
`pipeline:write` scope, and `WEIRKEY_RUNNER_TOKEN`. For an Atlassian API token instead, also set
`WEIRKEY_BITBUCKET_USER` to its account's email.

Weirkey runs the custom pipeline `weirkey` on `ref` with the variables `WEIRKEY_RUN_ID` and
`WEIRKEY_WORKSPACE`. Its step runs `terraform init`, then `weirkey terraform run`, which works as
on GitHub Actions. Start from
[`examples/bitbucket-pipelines/bitbucket-pipelines.yml`](examples/bitbucket-pipelines/bitbucket-pipelines.yml),
set `WEIRKEY_API_URL` in it and commit `weirkey-requirements.txt` as for GitLab CI. Keep
`WEIRKEY_RUNNER_TOKEN` and the cloud credentials as secured variables of the step's `weirkey` deployment environment, never as
repository or workspace variables, which every pipeline gets. On Bitbucket Premium, allow
deployments to that environment only from `ref` and only by admins, and give Weirkey's token
admin rights; otherwise anyone who can push to `ref` or run its pipelines can use them, so keep
the configuration in a repository used only by Weirkey. Bitbucket pauses a second deployment
to an environment until someone resumes it, so Weirkey runs one request per repository at a time
and refuses others until it finishes.

### CircleCI

```json
{"runner": "circleci", "repository": "gh/acme/infra", "ref": "main", "workspace": "live/payments"}
```

`repository` is the project slug from Project Settings and `workspace` the directory of the
configuration. Projects in GitHub App organizations have slugs like
`circleci/<org id>/<project id>` and also need `definition`, the pipeline definition's ID from
Project Settings > Pipelines; setting it elsewhere uses CircleCI's newer trigger API. CircleCI's
API can't trigger pipelines of GitLab projects, so use the GitLab CI runner for those. Set
`WEIRKEY_CIRCLECI_TOKEN` to a personal API token of a user who may trigger the project's
pipelines, and `WEIRKEY_RUNNER_TOKEN`; `WEIRKEY_CIRCLECI_URL` points at CircleCI Server, which
needs no `definition`.

Weirkey triggers a pipeline on `ref` with the pipeline parameters `weirkey_run` and
`workspace`. Its `weirkey` workflow runs only for API triggers with a run ID, and its job runs
`terraform init`, then `weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/circleci/config.yml`](examples/circleci/config.yml), set `WEIRKEY_API_URL` in it and
commit `weirkey-requirements.txt` as for GitLab CI. Keep `WEIRKEY_RUNNER_TOKEN` and the cloud credentials in the job's
`weirkey` context, never in project environment variables, which every job gets. Restrict the
context to this project and give it an expression restriction that allows only `ref`, such as
`pipeline.git.branch == "main"`. GitHub App projects can run the configuration from one branch
against a checkout of another, so add `and pipeline.config.ref == "refs/heads/main"` there.
Anyone who can push to `ref` can still use the context, so protect `ref`.

### AWS CodeBuild

```json
{"runner": "aws-codebuild", "project": "weirkey-infra", "region": "us-east-1", "ref": "main", "workspace": "live/payments"}
```

Weirkey starts a build of the CodeBuild `project` on `ref`, with the environment variables
`WEIRKEY_RUN_ID` and `WEIRKEY_WORKSPACE`. The buildspec runs `terraform init`, then
`weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/aws-codebuild/buildspec.yml`](examples/aws-codebuild/buildspec.yml), set
`WEIRKEY_API_URL` and the runner token's secret in it, and commit `weirkey-requirements.txt` as
for GitLab CI. Weirkey uses AWS's
default credentials, such as IRSA on its service account, and needs only `codebuild:StartBuild`
and `codebuild:StopBuild` on the project; set `WEIRKEY_RUNNER_TOKEN` too. Set the project's build
timeout long enough for a slow apply.

The build gets its cloud credentials from the project's service role and the runner token from
Secrets Manager. Whoever can start a build of the project can change its branch, buildspec and
variables, and so use both. Allow only Weirkey's role to call `codebuild:StartBuild`,
`codebuild:StartBuildBatch`, `codebuild:RetryBuild`, `codebuild:RetryBuildBatch`,
`codebuild:UpdateProject` and `codebuild:CreateWebhook` on it, give the project no webhook, and
protect `ref`.

### Google Cloud Build

```json
{"runner": "google-cloud-build", "project": "acme-infra", "location": "global", "trigger": "0e5f6a1b-2c3d-4e5f-8a9b-0c1d2e3f4a5b", "ref": "main", "workspace": "live/payments"}
```

Weirkey runs the manual trigger `trigger` (its ID) on `ref`, with the substitutions
`_WEIRKEY_RUN_ID` and `_WEIRKEY_WORKSPACE`. The build config runs `terraform init`, then
`weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/google-cloud-build/cloudbuild.yaml`](examples/google-cloud-build/cloudbuild.yaml),
set `WEIRKEY_API_URL` and the runner token's secret in it, and commit `weirkey-requirements.txt`
as for GitLab CI. Turn off the trigger's approval requirement, since Weirkey's approval replaces it. Weirkey uses Google's
Application Default Credentials, such as Workload Identity on its service account, which need
`roles/cloudbuild.builds.editor` on the project and permission to act as the trigger's service
account; set `WEIRKEY_RUNNER_TOKEN` too.

The build gets its cloud credentials from the trigger's service account and the runner token
from Secret Manager. Whoever can run the trigger or start builds in the project can change its
branch and substitutions, and so use both. Keep the trigger in a project where only Weirkey may
create builds, give nobody else permission to act as the trigger's service account, use a manual
trigger rather than one that runs on pushes, and protect `ref`.

### Buildkite

```json
{"runner": "buildkite", "repository": "acme/infra", "ref": "main", "workspace": "live/payments"}
```

`repository` is the organization and pipeline slugs. Weirkey creates a build of the pipeline on
`ref`, with the build environment variables `WEIRKEY_RUN_ID` and `WEIRKEY_WORKSPACE`. Its step
runs `terraform init`, then `weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/buildkite/pipeline.yml`](examples/buildkite/pipeline.yml), set `WEIRKEY_API_URL` in it
and commit `weirkey-requirements.txt` as for GitLab CI. Set `WEIRKEY_BUILDKITE_TOKEN` to an API access token, of a user
used only by Weirkey, with the `write_builds` scope, and set `WEIRKEY_RUNNER_TOKEN`.

Keep the runner token and cloud credentials in Buildkite secrets (agent 3.106 or later) whose
access policy allows only this pipeline, `ref`, and builds Weirkey's user created:

```yaml
- pipeline_slug: "infra"
  build_branch: "main"
  build_creator: "weirkey@acme.example"
```

Anyone who can create builds of the pipeline can set its environment, so the policy, not the
build's variables, is what keeps the credentials to Weirkey's builds. Don't give the agents cloud
credentials themselves, such as an instance role: any build of the pipeline, on any branch,
could use them.

### TeamCity

```json
{"runner": "teamcity", "build_configuration": "Infra_Weirkey", "ref": "main", "workspace": "live/payments"}
```

`build_configuration` is the build configuration's full ID, shown in its General settings; TeamCity
prefixes the example's `Weirkey` with the project ID. Weirkey queues a build of it on `ref`, with the
build parameters `env.WEIRKEY_RUN_ID` and `env.WEIRKEY_WORKSPACE`. Its step runs
`terraform init`, then `weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/teamcity/`](examples/teamcity/): put both files in `.teamcity/`, set `WEIRKEY_API_URL`
in `weirkey.sh`, and commit `weirkey-requirements.txt` as for GitLab CI. Give the VCS root a branch
specification such as `+:refs/heads/*`, so the build's branch name is `ref` itself. Set
`WEIRKEY_TEAMCITY_URL`, `WEIRKEY_TEAMCITY_TOKEN` (an access token of a user only Weirkey uses)
and `WEIRKEY_RUNNER_TOKEN`.

Anyone who may run builds of the configuration can start a custom build with any branch and
parameters, and so can use its runner token and cloud credentials. Keep the configuration in a
project where only Weirkey's user has the Run build permission, and only admins can edit
settings or push to `ref` and the versioned-settings branch: the build runs the step and
Terraform code from `ref` with those credentials.

### Tekton

```json
{"runner": "tekton", "namespace": "weirkey-terraform", "pipeline": "weirkey", "service_account": "terraform", "in_cluster": true, "ref": "main", "workspace": "live/payments"}
```

Weirkey creates a PipelineRun of the Pipeline, run as `service_account`, with the params
`revision` (`ref`), `weirkey-run-id` and `weirkey-workspace`. Its step clones the repository
at `revision`, then runs `terraform init` and `weirkey terraform run`, which works as on GitHub
Actions. Start from [`examples/tekton/pipeline.yaml`](examples/tekton/pipeline.yaml): set the
image, the repository URL and `WEIRKEY_API_URL`, commit `weirkey-requirements.txt` to that
repository as for GitLab CI, and create the Secret `weirkey-runner` with the runner token.
Weirkey reaches the cluster in-cluster (`"in_cluster": true`, with the chart's
`rbac.tektonNamespaces`) or through `WEIRKEY_KUBECONFIG` and `context`; it needs only `get` on
Pipelines and `create` and `patch` on PipelineRuns. Set `WEIRKEY_TEKTON_DASHBOARD_URL` to link runs
to the Tekton Dashboard.

Anyone who can create PipelineRuns, TaskRuns or Pods in the namespace, or read its Secrets, can
use the runner token and the service account's cloud identity. Keep the Pipeline in a
namespace where only Weirkey creates PipelineRuns, only admins can edit Pipelines, and nothing
else runs, and let only admins push to `ref`. Give the cloud identity (IRSA, Workload Identity)
to `service_account` only.

### Argo Workflows

```json
{"runner": "argo", "namespace": "weirkey-terraform", "template": "weirkey", "in_cluster": true, "ref": "main", "workspace": "live/payments"}
```

Weirkey creates a Workflow from the WorkflowTemplate `template`, with the parameters `revision`
(`ref`), `weirkey-run-id` and `weirkey-workspace`. The template sets the service account, which the example also lets Argo's executor record step
results with, and its
step clones the repository at `revision`, then runs `terraform init` and `weirkey terraform run`,
which works as on GitHub Actions. Start from
[`examples/argo/workflow-template.yaml`](examples/argo/workflow-template.yaml): set the image,
the repository URL and `WEIRKEY_API_URL`, commit `weirkey-requirements.txt` to that repository
as for GitLab CI, and create the Secret `weirkey-runner` with the runner token. Weirkey reaches
the cluster as for Tekton, with the chart's `rbac.argoNamespaces`; it needs only `get` on
WorkflowTemplates and `create` and `patch` on Workflows. It sets only fields that Argo's
`templateReferencing: Strict` allows, so turn that on in the controller to stop Workflows
overriding the template's service account. If the controller has an `instanceID`, set it as
`instance_id` so Workflows carry its label. Set `WEIRKEY_ARGO_URL` to the Argo Server UI to link
runs to it.

Anyone who can create Workflows, Pods or other templates in the namespace, or read its Secrets,
can use the runner token and the service account's cloud identity. Keep the template in a
namespace where only Weirkey creates Workflows, only admins can edit WorkflowTemplates, and
nothing else runs, and let only admins push to `ref`. Give the cloud identity (IRSA, Workload
Identity) to the template's service account only.

### Harness

```json
{"runner": "harness", "account": "abc123XYZ", "org": "default", "project": "infra", "pipeline": "weirkey", "ref": "main", "workspace": "live/payments"}
```

`account`, `org`, `project` and `pipeline` are the Harness identifiers. Weirkey executes the CI
pipeline with runtime inputs: the codebase builds branch `ref`, and the pipeline variables
`weirkey_run_id` and `weirkey_workspace` carry the run. Its step runs `terraform init`, then
`weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/harness/pipeline.yaml`](examples/harness/pipeline.yaml), and set `WEIRKEY_API_URL`,
the connector and the build infrastructure in it. Commit `weirkey-requirements.txt` as for GitLab
CI, and `weirkey-uv-requirements.txt` for the uv the step bootstraps its Python with:

```sh
echo 'uv==0.13.15' |
  uv pip compile --universal --generate-hashes - -o weirkey-uv-requirements.txt
```

Set `WEIRKEY_HARNESS_TOKEN` to an API key token of a service account used only by Weirkey, with
Pipeline Execute on this pipeline only, and set `WEIRKEY_RUNNER_TOKEN`. For self-managed Harness,
set `WEIRKEY_HARNESS_URL`.

Anyone who can execute the pipeline can choose its branch and variables, and so can use the
runner token and cloud credentials. Give Pipeline Execute on it only to Weirkey's service account,
and Pipeline Edit only to admins. Keep the runner token and cloud credentials in secrets and
connectors of a project only this pipeline uses, and protect `ref` so only admins can push to it.

### Flux (Tofu Controller) (experimental)

```json
{"runner": "flux", "namespace": "flux-system", "terraform": "payments", "workspace": "live/payments", "in_cluster": true}
```

For Terraform run by Flux's [Tofu Controller](https://flux-iac.github.io/tofu-controller/),
Weirkey approves the controller's plan instead of starting a run. `terraform` names a
`Terraform` object (`infra.contrib.fluxcd.io/v1alpha2`) in `namespace`, whose `spec.path` must
be `workspace`. The object needs `spec.storeReadablePlan: json` and no `approvePlan: auto`,
`disable` or `force`, so the controller plans and holds each plan until it's approved. After approval, Weirkey:
1. Clears any earlier `spec.approvePlan`, requests a reconcile and waits for the controller to
   finish planning.
2. Reads the pending plan's JSON from the `tfplan-<workspace>-<name>.json` Secret and checks
   every change, as for the other runners. The whole plan must fit the approval: the controller
   plans everything at the source revision, not just the approved resources.
3. Only then sets `spec.approvePlan` to that plan's ID, with the object's resource version as a
   precondition, so a plan made after the check is checked again rather than approved. A plan
   that doesn't match stays pending and unapproved. `terraform.plan` never approves.
4. Reports the controller's apply, which it never cancels, and clears `spec.approvePlan` once
   the apply ends, so no later plan at the same revision can reuse the approval. It also clears
   it when it stops watching first or a request fails, but an apply the controller already
   started goes on, so the request then fails with "outcome unknown" and says to check the
   object's status. If clearing fails, the error says to remove `spec.approvePlan` by hand. If
   the Weirkey server stops while watching, the approval stays until the next request for that
   system clears it.

The controller keeps the state, the runner pods and the cloud credentials. Weirkey may only get
and patch that one object and get its JSON plan Secret (the Helm chart's `rbac.fluxTerraforms`).
Anyone else who can patch the object, or push to its source, can approve or change what is
planned; give that only to admins. Plans over 1 MB, which the controller splits across Secrets,
are refused.

**Experimental: weaker guarantee.** The controller makes a new plan just before it applies,
and a plan ID names the source revision, not the plan's content. If the cloud changes between
Weirkey's check and that last plan, the controller applies the new plan under the approval.
Weirkey can't close this gap from outside the controller. Use this runner only where the
resources aren't changed outside Terraform, or use another runner for "only what was approved".

## Cloud resources through Kubernetes (ACK)

Systems of kind `ack` create, change and delete AWS resources through
[AWS Controllers for Kubernetes](https://aws-controllers-k8s.github.io/community/). The ACK
controller holds the AWS credentials; Weirkey writes its custom resources, exactly as approved,
and hands out nothing:

```bash
weirkey request --system aws-staging --action aws.apply \
  --resource buckets.s3.services.k8s.aws/payments-logs \
  --param 'spec={"name": "acme-payments-logs"}'
weirkey execute $REQ    # after approval; waits until ACK reports the bucket ready
```

| Action       | Resources                          | Params             | Weirkey does                                     |
|--------------|------------------------------------|--------------------|--------------------------------------------------|
| `aws.apply`  | one `<plural>.<group>/<name>`      | `spec` (needed)    | server-side applies the object with exactly that spec, then waits for `Ready` (or `ACK.ResourceSynced`) |
| `aws.delete` | one or more `<plural>.<group>/<name>` |                 | deletes the objects, then waits for ACK to delete the AWS resources |

Approvers see the whole spec, and policy can check it via `input.request.scope.params.spec`.
Weirkey only changes objects it created (labelled `app.kubernetes.io/managed-by: weirkey`), so
resources managed by GitOps or by hand are refused. An `ACK.Terminal` condition fails the
request with ACK's message. If the resource isn't ready by `wait_seconds` (or the end of the
approval window), the request still completes, recording `"ready": false`. If something else
changes the spec before it's ready, it records `superseded_by_generation` instead. A delete of
an object with ACK's `retain` deletion policy records `"cloud_resource_kept": true`. Cancelling
a request while it deletes several objects stops it before the next one: the evidence records
which were deleted (`resources`) and which were left (`not_started`). A delete already sent to
Kubernetes isn't undone.

Each system's `config`:

```json
{"context": "kind-weirkey", "namespace": "cloud", "kinds": ["buckets.s3.services.k8s.aws"],
 "annotations": {"services.k8s.aws/region": "eu-west-1"}, "wait_seconds": 600}
```

`kinds` lists the resource types requests may use; anything else is refused. `annotations` go on
every object. Requests can't set annotations, since ACK reads them for the region, the AWS
account and adopting existing resources. `context`, `in_cluster`, `namespace` and `namespaces`
work as for `kubernetes` systems. Weirkey's own identity needs get, create, patch and delete on
those resource types (the Helm chart's `rbac.cloudResources`).

## Azure resources through Kubernetes (ASO)

Systems of kind `aso` do the same for Azure through
[Azure Service Operator v2](https://azure.github.io/azure-service-operator/), with actions
`azure.apply` and `azure.delete` and API groups ending in `.azure.com`:

```bash
weirkey request --system azure-staging --action azure.apply \
  --resource resourcegroups.resources.azure.com/payments \
  --param 'spec={"location": "westeurope"}'
```

Config, ownership, `wait_seconds` and RBAC work as for `ack`, e.g.
`"kinds": ["resourcegroups.resources.azure.com"]`. A `Ready` condition with severity `Error`
fails the request with ASO's message; `Warning` means ASO is still retrying, so Weirkey keeps
waiting. Requests can't set annotations, since ASO reads them for credentials and the reconcile
policy. Weirkey sets `serviceoperator.azure.com/reconcile-policy: manage` on every new object, so
ASO's cluster-wide default reconcile policy can't make "deleted" in the evidence untrue. To keep
Azure resources when their object is deleted, set the annotation to `detach-on-delete` in the
system's `config.annotations`; deletes then record `"cloud_resource_kept": true`. Updates keep
a policy someone set on an existing object, unless `config.annotations` sets one. Weirkey never
applies to an object annotated `skip`, and refuses to delete one without a reconcile policy.

ASO manages, and on delete removes, whatever Azure resource a spec points at, and takes over one
that already exists. So specs can't point anywhere the approver doesn't see: `spec.owner` must
be `{"name": ...}`, an object in the request's namespace (never an `armId`); `spec.azureName` is
refused unless the system's config sets `"allow_azure_name": true`, so the Azure name is the
object's name; and the `armId` of any other reference (a `...Reference` field, or a list or
map in a `...References` field), and any ARM ID (`/subscriptions/<GUID>/...`) in any string outside
`tags`, `labels` and `annotations`, must lie under one of the ARM IDs in the system's
`config.arm_scopes`, each naming at least a subscription, e.g.
`["/subscriptions/<id>/resourceGroups/staging"]` (none are allowed without it). Give ASO an identity that reaches only the subscription or resource groups
the system is for.

## Google Cloud resources through Kubernetes (Config Connector)

Systems of kind `kcc` do the same for Google Cloud through
[Config Connector](https://cloud.google.com/config-connector/docs/overview), with actions
`gcp.apply` and `gcp.delete` and API groups ending in `.cnrm.cloud.google.com`:

```bash
weirkey request --system gcp-staging --action gcp.apply \
  --resource storagebuckets.storage.cnrm.cloud.google.com/acme-payments-logs \
  --param 'spec={"location": "EU"}'
```

Config, ownership, `wait_seconds` and RBAC work as for `ack`. Each system covers one Google
project, set with the `cnrm.cloud.google.com/project-id` annotation in its `annotations`;
Weirkey refuses systems without one. Requests can't name another project, folder or
organization anywhere in the spec: `folderRef` and `organizationRef` are refused at any depth,
as is any reference (a `...Ref` or `...Refs` field) whose `external` names
another project, a folder or an organization, or whose `namespace` is another namespace, as is
any other string (a KafkaConnect `secretPaths` entry, say) with a `projects/<id>` path for
another project or a `folders/<number>` or `organizations/<number>` path, outside `labels`,
`tags` and `annotations` maps (images, `projects/<id>/global/images/...`, are allowed from
Google's public image projects such as `debian-cloud` and from those listed in the system's
`config.image_projects`, except in IAM `resourceRef`s). Google writes some paths with the project number
(`projects/123456789/...`); those are refused unless the system's config sets
`"project_number": "123456789"`; so are folder or organization annotations in the system's config. A `projectRef`, or a
reference of kind `Project`, must be `{"external": "<the system's project>"}`. IAM objects'
`resourceRef` must name an object in the namespace, or carry an `external` with the system's
project in it; a bare global name, such as a bucket's, could be in any project. `resourceID`
is refused unless the system's config sets `"allow_resource_id": true`, so the cloud name is
the object's name. Some resources, such as `BigQueryConnectionConnection`,
ignore the annotation and take their project from `projectRef` or, without one, from the
namespace; so give those a `projectRef`, and annotate the namespace with the same project. Use a Google project that holds only
what Weirkey creates. Config Connector takes over an existing resource with the same name, so
in a shared project a create could adopt someone else's resource and a later delete would remove
it. A `Ready=False` condition with reason `ManagementConflict` or
`DependencyInvalid` fails the request; other reasons, such as `UpdateFailed`, mean Config
Connector is still retrying, so Weirkey keeps waiting. A delete with deletion policy `abandon`
records `"cloud_resource_kept": true`.

## Cloud resources through GitOps (Argo CD)

If Argo CD manages the cluster, give an `ack`, `aso` or `kcc` system a `gitops` config. Weirkey
then never writes to the cluster: it commits the approved object to the GitOps repository, and
Argo CD applies it.

```json
{"namespace": "cloud", "kinds": ["buckets.s3.services.k8s.aws"],
 "gitops": {"repo": "https://github.com/acme/gitops.git", "branch": "main",
            "path": "clusters/prod/weirkey", "argocd": {"application": "prod-cloud"}}}
```

After approval, for each resource:
1. Weirkey checks that the Argo CD application deploys `path` of `repo`, as a plain directory
   source with `directory: {recurse: true}` (Weirkey's files are in subdirectories, which Helm,
   Kustomize and non-recursive directory sources don't read), and refuses otherwise.
2. It commits `<path>/<namespace>/<plural>.<group>/<name>.json` to `branch`, or removes the
   file for a delete. It changes only files it wrote, labelled as for objects it creates.
3. It asks Argo CD to sync only that object, at that commit. A delete prunes only that object.
   An application with automated sync is synced to its own target revision instead, and must
   track `branch`.
4. It waits for the controller's outcome, as without GitOps. A failed Argo CD sync of the
   commit fails the request with Argo CD's message. The result records the commit. The file
   carries a `weirkey.dev/spec-sha256` annotation, so Weirkey only reads the outcome of an object
   applied from that commit.

`path` must be a directory only Weirkey writes to, inside the application's source path. Keep
the application's other files out of it. `argocd.app_namespace` names the application's
namespace when Argo CD has [applications in any namespace](https://argo-cd.readthedocs.io/en/stable/operator-manual/app-any-namespace/)
turned on.

What Weirkey needs:
- **Git:** `WEIRKEY_GITOPS_TOKEN`, a token that may push to `branch` of that one repository. A
  protected branch that requires pull requests would block it. Weirkey's commits are the
  approved change, so allow only this token to push without one, or use a repository only
  Weirkey writes to.
- **Argo CD:** `WEIRKEY_ARGOCD_URL` and `WEIRKEY_ARGOCD_TOKEN`, the token of a local account
  whose RBAC allows only `get` and `sync` on the configured applications, for example
  `p, role:weirkey, applications, get, prod/prod-cloud, allow` and the same with `sync`. Use an
  `https://` URL; a plain `http://` one sends the token unencrypted, so use it only for an Argo
  CD server reached inside the cluster's network.
- **Kubernetes:** `get` on the resource types, to read the outcome (the Helm chart's
  `rbac.gitopsCloudResources`). It never needs create, patch or delete.

## Policy

Set `WEIRKEY_OPA_URL` and Weirkey asks OPA for `data.weirkey.decision` on every scoped request.
The policy must return `{"outcome": "allow" | "require_approval" | "deny", "reasons": [...],
"version": "..."}`. If OPA is unreachable or returns anything else, the request is rejected
with HTTP 503 and nothing is recorded (fail closed). Without `WEIRKEY_OPA_URL`, every request
needs human approval.

The starter pack in [`policies/weirkey`](policies/weirkey/decision.rego):

| Rule                                                          | Outcome            |
|---------------------------------------------------------------|--------------------|
| No target system, wildcard resource, or duration over the cap (1h prod, 8h otherwise) | deny |
| Production write or Terraform run (including `plan`), agent acting in production, IAM, delete, scale above 10 replicas, or write not on the low-risk list | require approval |
| Read-only verb (`get`, `list`, `describe`, `logs`, `read`, `plan`), or a low-risk write (`kubernetes.rollout_restart`, `kubernetes.scale`) outside production | allow |

A system counts as production unless its environment is one of `dev`, `development`, `test`,
`testing`, `qa`, `sandbox`, `staging`, `stage` or `local`, so a label like `prod-eu` gets the
production rules.

The requester can never approve their own request; the core enforces that regardless of policy.
Test policies with `opa test policies`.

## Quick start

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12 or newer (development uses 3.15).

```bash
export WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=$(openssl rand -hex 32) WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
uv sync
uv run alembic -c server/alembic.ini upgrade head   # SQLite at ./weirkey.db by default
uv run uvicorn weirkey_server.main:app --reload
```

Or without a checkout, from PyPI (`weirkey-server` applies migrations, then serves on port 8000):

```bash
export WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=$(openssl rand -hex 32) WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
uvx weirkey-server
```

Or with Postgres via Docker Compose, using the same two variables:

```bash
docker compose up --build
```

The Postgres data lives in the `pgdata19` volume. Stacks created before Postgres 19 used
`pgdata` or `pgdata18`, which this release leaves untouched; to keep that data, dump it with the
old image and restore it into the new one.

API docs: http://localhost:8000/docs

Or on Kubernetes with the Helm chart in `charts/weirkey` (API plus an OPA sidecar with the
starter policies; SQLite on a volume unless you set `WEIRKEY_DATABASE_URL`):

```bash
export WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=$(openssl rand -hex 32) WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
helm install weirkey oci://ghcr.io/worked-fine-in-dev/charts/weirkey -n weirkey --create-namespace \
  --set secrets.WEIRKEY_BOOTSTRAP_ADMIN_TOKEN="$WEIRKEY_BOOTSTRAP_ADMIN_TOKEN" \
  --set secrets.WEIRKEY_EVIDENCE_KEY="$WEIRKEY_EVIDENCE_KEY" \
  --set 'rbac.namespaces={apps}'   # required: where Weirkey may act; or rbac.clusterWide=true
```

Save `WEIRKEY_EVIDENCE_KEY` somewhere safe. The data volume is kept when you uninstall, and a
reinstall must reuse the same key, or the existing evidence fails verification.

The chart gives Weirkey's ServiceAccount the permissions the Kubernetes executor needs, only in
`rbac.namespaces`, so a system with `{"in_cluster": true}` grants access in the same cluster.
Request ServiceAccounts go in `<release namespace>-access` (`rbac.accessNamespace`), the only
namespace where Weirkey may create tokens. Set `rbac.restartableDeployments` to the deployments
Weirkey may restart: without it Weirkey may patch every deployment in `rbac.namespaces`, so
whoever takes over its pod can run any image as any ServiceAccount there. Upgrading from 0.1.1
moves request ServiceAccounts, so let open log grants expire or cancel them first; Weirkey
can't delete the old ones afterwards, so delete any `weirkey-<request id>` ServiceAccount left in
those namespaces.
`rbac.clusterWide=true` grants them in every namespace, including `kube-system`; avoid it unless
you trust the Weirkey pod as much as a cluster admin. Settings are in
`charts/weirkey/values.yaml`; put real secrets in your own Secret and set `existingSecret`
(the pod doesn't restart when that Secret changes, so run `kubectl rollout restart` after
editing it; with chart-managed secrets, a `helm upgrade` that changes them restarts the pod,
but manifests rendered offline with `helm template`, as GitOps tools do, can't tell, so restart
it yourself there too).
The chart runs `ghcr.io/worked-fine-in-dev/weirkey-server`; use `charts/weirkey` instead of the
`oci://` reference to install from a checkout. `scripts/helm-smoke.sh` installs the chart on kind and walks a
restart and a log request end to end (CI runs it).

### Walkthrough

```bash
API=http://localhost:8000
JSON="Content-Type: application/json"
ADMIN="Authorization: Bearer $WEIRKEY_BOOTSTRAP_ADMIN_TOKEN"

# Register a target system and two people
SYS=$(curl -s -H "$JSON" -H "$ADMIN" -X POST $API/v1/systems \
  -d '{"name":"prod-cluster","kind":"kubernetes","environment":"production"}' | jq -r .id)
DEV=$(curl -s -H "$JSON" -H "$ADMIN" -X POST $API/v1/actors -d '{"kind":"human","name":"dev"}' | jq -r .token)
LEAD=$(curl -s -H "$JSON" -H "$ADMIN" -X POST $API/v1/actors -d '{"kind":"human","name":"lead","is_approver":true}' | jq -r .token)

# Dev asks for a scoped action; production needs a human, so it waits in pending_approval
REQ=$(curl -s -H "$JSON" -H "Authorization: Bearer $DEV" -X POST $API/v1/requests -d "{
  \"text\": \"Restart the payments pods in production for 30 minutes\",
  \"system_id\": \"$SYS\",
  \"scope\": {\"action\": \"kubernetes.rollout_restart\", \"resources\": [\"deployment/payments\"],
            \"duration_seconds\": 1800, \"params\": {\"namespace\": \"payments\"}}
}" | jq -r .id)

# Lead approves (dev cannot approve their own request); evidence shows every step
curl -s -H "$JSON" -H "Authorization: Bearer $LEAD" -X POST $API/v1/requests/$REQ/approvals -d '{"verdict":"approve"}'
curl -s -H "$ADMIN" "$API/v1/evidence?request_id=$REQ" | jq '.[].event_type'
curl -s -H "$ADMIN" $API/v1/evidence/verify
```

## API

| Method & path                         | Who            | Purpose                              |
|---------------------------------------|----------------|--------------------------------------|
| `GET /healthz`                        | anyone         | Liveness                             |
| `POST /v1/actors`                     | admin          | Create a human or agent; returns token |
| `GET /v1/actors`, `GET /v1/actors/me` | admin / any    | List actors / who am I               |
| `PATCH /v1/actors/{id}`               | admin          | Set `external_id`, `is_approver`, or `disabled` (revokes its tokens) |
| `POST /v1/actors/{id}/tokens`         | admin          | Issue another API token              |
| `DELETE /v1/actors/{id}/tokens`       | admin          | Revoke all of an actor's tokens      |
| `POST /v1/actors/me/tokens`           | any            | Replace your tokens (e.g. after a leak) |
| `POST /v1/systems`, `GET /v1/systems` | admin / any    | Register / list target systems       |
| `POST /v1/requests`                   | any            | Submit text and/or a scoped request  |
| `GET /v1/requests[/{id}]`             | any*           | List / fetch requests                |
| `POST /v1/requests/{id}/scope`        | requester      | Set scope on a text-only request     |
| `POST /v1/requests/{id}/approvals`    | approver/admin | Approve or deny                      |
| `POST /v1/requests/{id}/execute`      | requester      | Weirkey makes the change (restart, scale) |
| `POST /v1/requests/{id}/credentials`  | requester      | Issue short-lived credentials (once) |
| `POST /v1/requests/{id}/cancel`       | requester/admin| Cancel; revokes live credentials     |
| `GET /v1/evidence`                    | admin, or any with `request_id` | Read the evidence log |
| `GET /v1/evidence/verify`             | admin          | Verify the hash chain                |
| `POST /v1/slack/interactions`, `POST /v1/slack/commands` | Slack (signed) | Approval buttons, `/weirkey` |

\* Agents only see requests they made.

The full spec is committed at `server/openapi.json`; CI fails if it drifts from the code
(regenerate with `uv run python -m weirkey_server.openapi > server/openapi.json`).

## Configuration

| Variable                          | Default                  |
|-----------------------------------|--------------------------|
| `WEIRKEY_DATABASE_URL`            | `sqlite:///./weirkey.db` |
| `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`   | unset (no admin created; unsetting it later revokes it) |
| `WEIRKEY_EVIDENCE_KEY`            | unset (unkeyed SHA-256; set it in production) |
| `WEIRKEY_BOOTSTRAP_ADMIN_NAME`    | `admin`                  |
| `WEIRKEY_MAX_REQUEST_TTL_SECONDS` | `28800`                  |
| `WEIRKEY_OPA_URL`                 | unset (approval for all) |
| `WEIRKEY_OPA_DECISION_PATH`       | `weirkey/decision`       |
| `WEIRKEY_OPA_TIMEOUT_SECONDS`     | `5.0`                    |
| `WEIRKEY_LLM_URL`                 | unset (built-in rules)   |
| `WEIRKEY_LLM_MODEL`               | `gpt-4o-mini`            |
| `WEIRKEY_LLM_API_KEY`             | unset                    |
| `WEIRKEY_LLM_TIMEOUT_SECONDS`     | `20.0`                   |
| `WEIRKEY_SLACK_SIGNING_SECRET`    | unset (Slack routes off) |
| `WEIRKEY_SLACK_BOT_TOKEN`         | unset (no cards posted)  |
| `WEIRKEY_SLACK_APPROVAL_CHANNEL`  | unset (no cards posted)  |
| `WEIRKEY_SLACK_API_URL`           | `https://slack.com/api`  |
| `WEIRKEY_BACKSTAGE_AUTH_URL`      | unset (Backstage sign-in off) |
| `WEIRKEY_OIDC_ISSUER`             | unset (OIDC sign-in off) |
| `WEIRKEY_OIDC_CLIENT_ID`          | unset (OIDC sign-in off) |
| `WEIRKEY_OIDC_USER_CLAIM`         | `sub`                    |
| `WEIRKEY_KUBECONFIG`              | unset (`~/.kube/config`) |
| `WEIRKEY_KUBERNETES_ACCESS_NAMESPACE` | unset (target namespace) |
| `WEIRKEY_HCP_TERRAFORM_TOKEN`     | unset (HCP Terraform runs refused) |
| `WEIRKEY_HCP_TERRAFORM_ADDRESS`   | `https://app.terraform.io` |
| `WEIRKEY_SPACELIFT_ENDPOINT`      | unset (Spacelift runs refused) |
| `WEIRKEY_SPACELIFT_API_KEY_ID`    | unset                    |
| `WEIRKEY_SPACELIFT_API_KEY_SECRET`| unset                    |
| `WEIRKEY_ATLANTIS_URL`            | unset (Atlantis runs refused) |
| `WEIRKEY_ATLANTIS_TOKEN`          | unset                    |
| `WEIRKEY_GITHUB_ACTIONS_TOKEN`    | unset (GitHub Actions runs refused) |
| `WEIRKEY_GITHUB_API_URL`          | `https://api.github.com` |
| `WEIRKEY_GITLAB_TOKEN`            | unset (GitLab CI runs refused) |
| `WEIRKEY_GITLAB_URL`              | `https://gitlab.com`     |
| `WEIRKEY_AZURE_DEVOPS_TOKEN`      | unset (Azure DevOps runs refused) |
| `WEIRKEY_AZURE_DEVOPS_URL`        | `https://dev.azure.com`  |
| `WEIRKEY_JENKINS_URL`             | unset (Jenkins runs refused) |
| `WEIRKEY_JENKINS_USER`            | unset                    |
| `WEIRKEY_JENKINS_TOKEN`           | unset                    |
| `WEIRKEY_BITBUCKET_TOKEN`         | unset (Bitbucket Pipelines runs refused) |
| `WEIRKEY_BITBUCKET_USER`          | unset (access token)     |
| `WEIRKEY_BITBUCKET_API_URL`       | `https://api.bitbucket.org/2.0` |
| `WEIRKEY_CIRCLECI_TOKEN`          | unset (CircleCI runs refused) |
| `WEIRKEY_CIRCLECI_URL`            | `https://circleci.com`   |
| `WEIRKEY_BUILDKITE_TOKEN`         | unset (Buildkite runs refused) |
| `WEIRKEY_BUILDKITE_API_URL`       | `https://api.buildkite.com` |
| `WEIRKEY_TEAMCITY_URL`            | unset (TeamCity runs refused) |
| `WEIRKEY_TEAMCITY_TOKEN`          | unset (TeamCity runs refused) |
| `WEIRKEY_TEKTON_DASHBOARD_URL`    | unset (Tekton runs have no URL) |
| `WEIRKEY_ARGO_URL`                | unset (Argo runs have no URL) |
| `WEIRKEY_HARNESS_TOKEN`           | unset (Harness runs refused) |
| `WEIRKEY_HARNESS_URL`             | `https://app.harness.io` |
| `WEIRKEY_RUNNER_TOKEN`            | unset (pipeline step callbacks off) |
| `WEIRKEY_GITOPS_TOKEN`            | unset (GitOps changes off) |
| `WEIRKEY_GITOPS_USERNAME`         | `x-access-token`         |
| `WEIRKEY_GITOPS_AUTHOR_NAME`      | `Weirkey`                |
| `WEIRKEY_GITOPS_AUTHOR_EMAIL`     | `weirkey@weirkey.invalid` |
| `WEIRKEY_ARGOCD_URL`              | unset (GitOps changes off) |
| `WEIRKEY_ARGOCD_TOKEN`            | unset (GitOps changes off) |
| `WEIRKEY_SWEEP_INTERVAL_SECONDS`  | `30` (`0` turns it off)  |

`WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`, `WEIRKEY_EVIDENCE_KEY` and `WEIRKEY_RUNNER_TOKEN` must be at
least 32 characters. Keep `WEIRKEY_EVIDENCE_KEY` stable: changing it
makes existing events fail verification.

**Identities.** Give each person one human actor; to link Slack or Backstage later, set
`external_id` on that actor instead of creating another. Whoever minted a token, or last set an actor's
`external_id`, can act as that actor, even after rotation. So a request can't be approved by
the admin who issued the token or linked the login it was submitted or scoped with, nor with
a token or sign-in that the requester (or the agent's owner) issued or linked. An admin's
own request needs an approver whose token or link another admin set up. Links made before
Weirkey recorded who set them, and requests submitted before then, count as set up by any
admin: an admin's request can't be approved through such a link, and such a request needs a
non-admin approver. To clear that, an admin the request doesn't involve re-sends the actor's
current `external_id` (`PATCH /v1/actors/{id}`).

**Capacity.** `weirkey execute` on a `terraform` system holds one of the replica's 40 request
threads while it waits for the run, so a replica serves about 40 runs at once; further calls
wait for a free thread. Add replicas to serve more. A run outlives a restart of the replica
that started it: the runner keeps it, and Weirkey records `"status": "applying"` with its URL.

## Development

```bash
uv sync
uv run pre-commit install
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy server/src sdk-python/src
# Against Postgres:
WEIRKEY_TEST_DATABASE_URL=postgresql+psycopg://weirkey:weirkey@localhost:5432/weirkey uv run pytest
# Policies, and the API against a local OPA server:
opa test policies
opa run --server policies &  WEIRKEY_TEST_OPA_URL=http://localhost:8181 uv run pytest server/tests/test_policy.py
# The Kubernetes and cloud controller executors against a real cluster (kind):
kind create cluster --name weirkey
WEIRKEY_TEST_KUBECONFIG=~/.kube/config uv run pytest server/tests/test_k8s.py server/tests/test_controllers.py
# New migration after changing models:
uv run alembic -c server/alembic.ini revision --autogenerate -m "describe change"
```

Layout:

| Path | What it is |
|---|---|
| `server/` | `weirkey-server`: the control plane, its migrations, tests and container image |
| `sdk-python/` | `weirkey` on PyPI: the `weirkey` CLI, with only `httpx` and `typer` as dependencies |
| `policies/` | Starter Rego policy packs |
| `docker-compose.yml` | Local stack: API, Postgres, OPA |

Inside `server/src/weirkey_server/`: `models.py` (data model), `lifecycle.py` (request state
machine), `evidence.py` (hash chain), `policy.py` (policy engine interface), `intake.py` (AI
proposers), `slack.py` (approval cards, signatures), `execution.py` (issue/revoke/sweep),
`k8s.py` (Kubernetes executor), `terraform/` (Terraform executor and runners), `api/` (FastAPI routes). The CLI is
`sdk-python/src/weirkey/cli.py`.

## Roadmap

1. Core API, data model, evidence log — *done*
2. OPA policy engine + starter Rego pack — *done*
3. AI intake: plain language → scoped request, with a no-LLM stub — *done*
4. Slack approvals and CLI — *done*
5. Kubernetes executor with short-lived, scoped ServiceAccount tokens — *done*
6. Python and TypeScript SDKs, MCP server, Helm chart and release pipeline — *done*
7. CI/CD gate: GitHub Action and `weirkey gate` — *done*
8. Terraform executor that hands approved, plan-checked runs to your Terraform runner — *done*
9. Backstage plugin and thin web UI

## License

[Apache License 2.0](LICENSE), except files under `ee/`, which use the
[Weirkey Enterprise License](ee/LICENSE). [ee/README.md](ee/README.md) lists which features are
free and which are Enterprise. Contributions need the [CLA](CLA.md), plus the
[corporate CLA](CCLA.md) if your employer owns your work; see
[CONTRIBUTING.md](CONTRIBUTING.md). "Weirkey" is a trademark of Worked Fine In Dev LLC
([TRADEMARKS.md](TRADEMARKS.md)).
