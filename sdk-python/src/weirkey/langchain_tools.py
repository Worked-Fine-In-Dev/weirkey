"""LangChain tools that let agents ask Weirkey for access (needs `weirkey[langchain]`).

    from weirkey.langchain_tools import weirkey_tools
    agent = create_agent(model, tools=weirkey_tools(), system_prompt=WEIRKEY_INSTRUCTIONS)

The tools are the same as the MCP server's, defined in `weirkey.agent_tools`. They work with
any LangChain or LangGraph agent. API errors come back to the model as the tool's result
instead of stopping the agent.
"""

from collections.abc import Callable, Iterable

from langchain_core.tools import BaseTool, StructuredTool, ToolException

from weirkey.agent_tools import INSTRUCTIONS, AccessTools
from weirkey.client import Client

WEIRKEY_INSTRUCTIONS = INSTRUCTIONS

__all__ = ["WEIRKEY_INSTRUCTIONS", "weirkey_tools"]


def weirkey_tools(
    make_client: Callable[[], Client] = Client,
    *,
    include: Iterable[str] | None = None,
) -> list[BaseTool]:
    """Return Weirkey's access tools for a LangChain agent.

    `make_client` builds a `weirkey.Client` per call; the default reads `WEIRKEY_API_URL` and
    `WEIRKEY_TOKEN`. Give the agent an agent token, which the API never lets approve.
    `include` limits the tools by name, e.g. `["request_access", "check_request"]`.
    """
    names = AccessTools.NAMES if include is None else tuple(include)
    if unknown := set(names) - set(AccessTools.NAMES):
        raise ValueError(f"unknown Weirkey tools: {', '.join(sorted(unknown))}")
    tools = AccessTools(make_client, error=ToolException)
    return [
        StructuredTool.from_function(
            getattr(tools, name), name=name, handle_tool_error=True, parse_docstring=False
        )
        for name in names
    ]
