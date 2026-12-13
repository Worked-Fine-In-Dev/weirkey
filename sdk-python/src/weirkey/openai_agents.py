"""OpenAI Agents SDK tools that let agents ask Weirkey for access (needs `weirkey[openai-agents]`).

    from agents import Agent
    from weirkey.openai_agents import WEIRKEY_INSTRUCTIONS, weirkey_tools
    agent = Agent(name="ops", instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())

The tools are the same as the MCP server's, defined in `weirkey.agent_tools`. API errors come
back to the model as the tool's result instead of stopping the agent; other errors get the
SDK's generic message.
"""

import functools
import json
from collections.abc import Callable, Iterable
from typing import Any

from agents import FunctionTool, RunContextWrapper, function_tool
from agents.tool import default_tool_error_function

from weirkey.agent_tools import INSTRUCTIONS, AccessTools
from weirkey.client import Client, WeirkeyError

WEIRKEY_INSTRUCTIONS = INSTRUCTIONS

__all__ = ["WEIRKEY_INSTRUCTIONS", "weirkey_tools"]


def _report(ctx: RunContextWrapper[Any], error: Exception) -> str:
    if isinstance(error, WeirkeyError):
        return f"Weirkey error: {error}"
    return default_tool_error_function(ctx, error)


def _as_json(method: Callable[..., Any]) -> Callable[..., str]:
    # The SDK sends a dict result to the model as its Python repr; send JSON instead.
    @functools.wraps(method)
    def tool(*args: Any, **kwargs: Any) -> str:
        return json.dumps(method(*args, **kwargs))

    tool.__annotations__ = {**method.__annotations__, "return": str}
    return tool


def weirkey_tools(
    make_client: Callable[[], Client] = Client,
    *,
    include: Iterable[str] | None = None,
) -> list[FunctionTool]:
    """Return Weirkey's access tools for an OpenAI Agents SDK agent.

    `make_client` builds a `weirkey.Client` per call; the default reads `WEIRKEY_API_URL` and
    `WEIRKEY_TOKEN`. Give the agent an agent token, which the API never lets approve.
    `include` limits the tools by name, e.g. `["request_access", "check_request"]`.
    """
    names = AccessTools.NAMES if include is None else tuple(include)
    if unknown := set(names) - set(AccessTools.NAMES):
        raise ValueError(f"unknown Weirkey tools: {', '.join(sorted(unknown))}")
    tools = AccessTools(make_client)
    return [
        function_tool(
            _as_json(getattr(tools, name)),
            name_override=name,
            use_docstring_info=True,
            failure_error_function=_report,
        )
        for name in names
    ]
