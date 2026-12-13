"""CrewAI tools that let agents ask Weirkey for access.

Needs `weirkey[crewai]`.

    from crewai import Agent
    from weirkey.crewai import WEIRKEY_INSTRUCTIONS, weirkey_tools
    agent = Agent(role="ops", goal=..., backstory=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())

The tools are the same as the MCP server's, defined in `weirkey.agent_tools`. API errors come
back to the model as the tool's result, prefixed "Weirkey error:"; other errors are handled as
CrewAI handles any tool error.
"""

import functools
import json
from collections.abc import Callable, Iterable
from typing import Any

from crewai.tools import BaseTool, tool

from weirkey.agent_tools import INSTRUCTIONS, AccessTools
from weirkey.client import Client, WeirkeyError

WEIRKEY_INSTRUCTIONS = INSTRUCTIONS

__all__ = ["WEIRKEY_INSTRUCTIONS", "weirkey_tools"]


def _as_json(method: Callable[..., Any]) -> Callable[..., str]:
    @functools.wraps(method)
    def call(*args: Any, **kwargs: Any) -> str:
        try:
            return json.dumps(method(*args, **kwargs))
        except WeirkeyError as exc:
            return f"Weirkey error: {exc}"

    call.__annotations__ = {**method.__annotations__, "return": str}
    return call


def weirkey_tools(
    make_client: Callable[[], Client] = Client,
    *,
    include: Iterable[str] | None = None,
) -> list[BaseTool]:
    """Return Weirkey's access tools for a CrewAI agent.

    `make_client` builds a `weirkey.Client` per call; the default reads `WEIRKEY_API_URL` and
    `WEIRKEY_TOKEN`. Give the agent an agent token, which the API never lets approve.
    `include` limits the tools by name, e.g. `["request_access", "check_request"]`.
    """
    names = AccessTools.NAMES if include is None else tuple(include)
    if unknown := set(names) - set(AccessTools.NAMES):
        raise ValueError(f"unknown Weirkey tools: {', '.join(sorted(unknown))}")
    tools = AccessTools(make_client)
    made = [tool(name)(_as_json(getattr(tools, name))) for name in names]
    for t in made:
        # Requests change state and their status changes, so a cached answer would be wrong.
        t.cache_function = lambda _args, _result: False
    return made
