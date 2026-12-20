# Weirkey for MCP agents

Gives Claude, Cursor or any MCP client tools to ask Weirkey for infrastructure access.

1. Create an agent owned by you (admin): `weirkey actors add my-agent --kind agent --owner <your actor id>`.
   Agents can request access but can never approve it.
2. Add [mcp.json](mcp.json) to your client's MCP config (Claude Desktop, Cursor, Windsurf) with
   the agent's token, or for Claude Code:

   ```bash
   claude mcp add weirkey --env WEIRKEY_TOKEN=<token> -- uvx --from 'weirkey[mcp]' weirkey mcp
   ```
3. Ask the agent something like "restart the payments deployment in staging". It calls
   `request_access`, waits for an approver's decision in Slack or the CLI, then calls `execute_change`,
   and Weirkey makes exactly the approved restart. For read access such as logs it collects a
   short-lived kubeconfig with `get_credentials` and cancels the request when done.

## VS Code

For VS Code's `.vscode/mcp.json` configuration format, create
the file in your workspace with the following content:

```json
{
  "servers": {
    "weirkey": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "weirkey[mcp]", "weirkey", "mcp"],
      "env": {
        "WEIRKEY_API_URL": "http://localhost:8000",
        "WEIRKEY_TOKEN": "<the agent's Weirkey token>"
      }
    }
  }
}
```

Replace the token placeholder with your agent's Weirkey token.
Do not commit the actual token to version control.

For newer Copilot configurations, see the
[VS Code MCP configuration reference](https://code.visualstudio.com/docs/agents/reference/mcp-configuration).
