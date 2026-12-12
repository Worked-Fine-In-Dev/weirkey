"""Google Agent Development Kit (ADK) tools that let agents ask Weirkey for access.

Needs `weirkey[google-adk]`.

    from google.adk.agents import LlmAgent
    from weirkey.google_adk import WEIRKEY_INSTRUCTIONS, weirkey_tools
    agent = LlmAgent(name="ops", model=..., instruction=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())

The tools are the same as the MCP server's, defined in `weirkey.agent_tools`. API errors come
back to the model as `{"error": ...}` instead of stopping the agent; other errors stop the run,
as ADK does for any tool.
"""

import asyncio
import functools
from collections.abc import Callable, Coroutine, Iterable
from typing import Any

from google.adk.tools.function_tool import FunctionTool

from weirkey.agent_tools import INSTRUCTIONS, AccessTools
from weirkey.client import Client, WeirkeyError

WEIRKEY_INSTRUCTIONS = INSTRUCTIONS

__all__ = ["WEIRKEY_INSTRUCTIONS", "weirkey_tools"]


def _async(method: Callable[..., Any]) -> Callable[..., Coroutine[Any, Any, Any]]:
    # ADK runs sync tools on the event loop, and a tool may wait minutes for a human.
    @functools.wraps(method)
    async def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(method, *args, **kwargs)
        except WeirkeyError as exc:
            return {"error": f"Weirkey error: {exc}"}

    return call


def weirkey_tools(
    make_client: Callable[[], Client] = Client,
    *,
    include: Iterable[str] | None = None,
) -> list[FunctionTool]:
    """Return Weirkey's access tools for a Google ADK agent.

    `make_client` builds a `weirkey.Client` per call; the default reads `WEIRKEY_API_URL` and
    `WEIRKEY_TOKEN`. Give the agent an agent token, which the API never lets approve.
    `include` limits the tools by name, e.g. `["request_access", "check_request"]`.
    """
    names = AccessTools.NAMES if include is None else tuple(include)
    if unknown := set(names) - set(AccessTools.NAMES):
        raise ValueError(f"unknown Weirkey tools: {', '.join(sorted(unknown))}")
    tools = AccessTools(make_client)
    return [FunctionTool(_async(getattr(tools, name))) for name in names]
