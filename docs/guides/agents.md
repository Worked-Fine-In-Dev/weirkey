# Agent frameworks

## LangChain tools

`pip install 'weirkey[langchain]'` gives LangChain and LangGraph agents the same tools as the
MCP server. Setup: [examples/langchain](https://github.com/Worked-Fine-In-Dev/weirkey/tree/main/examples/langchain).

```python
from langchain.agents import create_agent
from weirkey.langchain_tools import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = create_agent(model, tools=weirkey_tools(), system_prompt=WEIRKEY_INSTRUCTIONS)
```

## OpenAI Agents SDK tools

`pip install 'weirkey[openai-agents]'` gives OpenAI Agents SDK agents the same tools as the
MCP server. Example: [examples/openai-agents](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/openai-agents/agent.py).

```python
from agents import Agent
from weirkey.openai_agents import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = Agent(name="ops", instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())
```

Weirkey API errors, such as a denied request, come back to the model as the tool result; other
errors get the SDK's generic message. `get_credentials` returns only the kubeconfig's path.

## Microsoft Agent Framework tools

`pip install 'weirkey[agent-framework]'` gives Microsoft Agent Framework agents the same tools as
the MCP server. Example: [examples/agent-framework](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/agent-framework/agent.py).

```python
from agent_framework import Agent
from weirkey.agent_framework import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = Agent(client, instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())
```

Weirkey API errors, such as a denied request, come back to the model as the tool result; other
errors get the framework's generic message. `get_credentials` returns only the kubeconfig's path.

## Google ADK tools

`pip install 'weirkey[google-adk]'` gives Google Agent Development Kit agents the same tools as
the MCP server. Example: [examples/google-adk](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/google-adk/agent.py).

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
[examples/crewai](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/crewai/crew.py).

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
Example: [examples/llama-index](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/llama-index/agent.py).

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
[examples/bedrock-agents](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/bedrock-agents/deploy.py).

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
[examples/azure-ai-foundry](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/azure-ai-foundry/agent.py).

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
[examples/vertex-agent-engine](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/vertex-agent-engine/deploy.py).

```python
agent_engines.create(
    agent_engines.AdkApp(agent=agent),
    requirements=["weirkey[google-adk]", "google-cloud-aiplatform[agent_engines,adk]"],
    env_vars={"WEIRKEY_API_URL": ..., "WEIRKEY_TOKEN": SecretRef(secret=..., version="latest")},
    service_account=...,
)
```
