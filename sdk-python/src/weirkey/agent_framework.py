"""Microsoft Agent Framework tools that let agents ask Weirkey for access.

Needs `weirkey[agent-framework]`.

    from agent_framework import Agent
    from weirkey.agent_framework import WEIRKEY_INSTRUCTIONS, weirkey_tools
    agent = Agent(client, instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())

The tools are the same as the MCP server's, defined in `weirkey.agent_tools`. API errors come
back to the model as the tool's result instead of stopping the agent; other errors get the
framework's generic message.
"""

import functools
from collections.abc import Callable, Iterable
from typing import Any

from agent_framework import FunctionTool, tool

from weirkey.agent_tools import INSTRUCTIONS, AccessTools
from weirkey.client import Client, WeirkeyError

WEIRKEY_INSTRUCTIONS = INSTRUCTIONS

__all__ = ["WEIRKEY_INSTRUCTIONS", "weirkey_tools"]


def _report_api_errors(method: Callable[..., Any]) -> Callable[..., Any]:
    # The framework replaces every exception with "Error: Function failed.", which leaves the
    # model unable to tell "not approved yet" from a broken call.
    @functools.wraps(method)
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return method(*args, **kwargs)
        except WeirkeyError as exc:
            return f"Weirkey error: {exc}"

    return call


def weirkey_tools(
    make_client: Callable[[], Client] = Client,
    *,
    include: Iterable[str] | None = None,
) -> list[FunctionTool]:
    """Return Weirkey's access tools for a Microsoft Agent Framework agent.

    `make_client` builds a `weirkey.Client` per call; the default reads `WEIRKEY_API_URL` and
    `WEIRKEY_TOKEN`. Give the agent an agent token, which the API never lets approve.
    `include` limits the tools by name, e.g. `["request_access", "check_request"]`.
    """
    names = AccessTools.NAMES if include is None else tuple(include)
    if unknown := set(names) - set(AccessTools.NAMES):
        raise ValueError(f"unknown Weirkey tools: {', '.join(sorted(unknown))}")
    tools = AccessTools(make_client)
    return [tool(_report_api_errors(getattr(tools, name)), name=name) for name in names]
