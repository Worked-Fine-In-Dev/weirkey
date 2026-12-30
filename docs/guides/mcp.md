# MCP server

`weirkey mcp` (install `weirkey[mcp]`) runs an MCP server on stdio, so coding agents and AI clients
(Claude Code, Cursor, Codex, Windsurf, Claude Desktop, and any MCP client) can ask for access with
no code. Setup: [examples/mcp](https://github.com/Worked-Fine-In-Dev/weirkey/tree/main/examples/mcp).
It's listed in the [MCP Registry](https://registry.modelcontextprotocol.io) as
`com.weirkey/weirkey`.

| Tool | What it does |
|---|---|
| `request_access` | Ask in plain language; optionally wait up to 10 min for a human's decision |
| `check_request` | Status, policy reasons and approvals; can also wait |
| `execute_change` | Weirkey makes an approved change (Kubernetes, GitOps, or cloud resources) itself and returns what changed |
| `get_credentials` | For read access such as logs: writes the kubeconfig to a mode-600 file under `~/.weirkey/credentials` and returns its path, so the token never enters the model's context |
| `cancel_request` | Revoke access when done |
| `list_my_requests`, `list_systems` | Look things up |

There is no approve tool. Give the agent an agent token, which the API never lets approve.
