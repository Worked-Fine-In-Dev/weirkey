"""MCP server that lets AI agents ask Weirkey for access: `weirkey mcp` (needs `weirkey[mcp]`).

The tools are defined in `weirkey.agent_tools`.
"""

from collections.abc import Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from weirkey import __version__
from weirkey.agent_tools import INSTRUCTIONS, AccessTools
from weirkey.client import Client

ANNOTATIONS = {
    **{name: ToolAnnotations(read_only_hint=True) for name in AccessTools.READ_ONLY},
    "cancel_request": ToolAnnotations(destructive_hint=True, idempotent_hint=True),
}


def build_server(make_client: Callable[[], Client] = Client) -> MCPServer:
    server = MCPServer("weirkey", instructions=INSTRUCTIONS, version=__version__)
    tools = AccessTools(make_client, error=ToolError)
    for name in AccessTools.NAMES:
        server.tool(name=name, annotations=ANNOTATIONS.get(name))(getattr(tools, name))
    return server


def main() -> None:
    build_server().run("stdio")
