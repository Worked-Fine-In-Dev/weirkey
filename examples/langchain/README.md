# Weirkey for LangChain agents

Gives any LangChain or LangGraph agent the same access tools as the [MCP server](../mcp):
`request_access`, `check_request`, `execute_change`, `get_credentials`, `cancel_request`,
`list_my_requests` and `list_systems`. There is no approve tool.

1. Create an agent owned by you (admin): `weirkey actors add my-agent --kind agent --owner <your actor id>`.
   Agents can request access but can never approve it.
2. Install: `pip install 'weirkey[langchain]' langchain langchain-anthropic` (or your model's provider package).
3. Run [agent.py](agent.py) with the agent's token:

   ```bash
   export WEIRKEY_API_URL=https://weirkey.example.com WEIRKEY_TOKEN=<agent token>
   MODEL=anthropic:<model> python agent.py "restart the payments deployment in staging"
   ```

   The agent calls `request_access`, waits for an approver's decision in Slack or the CLI, then
   calls `execute_change`, and Weirkey makes exactly the approved restart.

In your own agent:

```python
from weirkey import Client
from weirkey.langchain_tools import WEIRKEY_INSTRUCTIONS, weirkey_tools

tools = weirkey_tools()  # reads WEIRKEY_API_URL / WEIRKEY_TOKEN
tools = weirkey_tools(include=["request_access", "check_request", "cancel_request"])
tools = weirkey_tools(lambda: Client(url, token))  # your own client
```

In a hand-built LangGraph graph, put the tools in a `ToolNode`:

```python
from langgraph.prebuilt import ToolNode, tools_condition

graph.add_node("tools", ToolNode(weirkey_tools()))
graph.add_conditional_edges("model", tools_condition)
```

API errors, such as a denied request or a credential already collected, come back to the model
as the tool result instead of stopping the agent. `get_credentials` writes the kubeconfig to a
mode-600 file under `~/.weirkey/credentials` and returns only its path, so the token never
enters the model's context.
