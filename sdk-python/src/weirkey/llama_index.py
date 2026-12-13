"""LlamaIndex tools that let agents ask Weirkey for access.

Needs `weirkey[llama-index]`.

    from llama_index.core.agent.workflow import FunctionAgent
    from weirkey.llama_index import WEIRKEY_INSTRUCTIONS, weirkey_tools
    agent = FunctionAgent(tools=weirkey_tools(), llm=..., system_prompt=WEIRKEY_INSTRUCTIONS)

The tools are the same as the MCP server's, defined in `weirkey.agent_tools`. API errors come
back to the model as the tool result instead of stopping the agent; other errors are handled
as LlamaIndex handles any tool error.
"""

import functools
import json
from collections.abc import Callable, Iterable
from typing import Any

from llama_index.core.tools import FunctionTool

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

    return call


def weirkey_tools(
    make_client: Callable[[], Client] = Client,
    *,
    include: Iterable[str] | None = None,
) -> list[FunctionTool]:
    """Return Weirkey's access tools for a LlamaIndex agent.

    `make_client` builds a `weirkey.Client` per call; the default reads `WEIRKEY_API_URL` and
    `WEIRKEY_TOKEN`. Give the agent an agent token, which the API never lets approve.
    `include` limits the tools by name, e.g. `["request_access", "check_request"]`.
    Async agents run each call in a worker thread, so a long wait doesn't block the event loop.
    """
    names = AccessTools.NAMES if include is None else tuple(include)
    if unknown := set(names) - set(AccessTools.NAMES):
        raise ValueError(f"unknown Weirkey tools: {', '.join(sorted(unknown))}")
    tools = AccessTools(make_client)
    return [
        FunctionTool.from_defaults(
            fn=_as_json(method := getattr(tools, name)),
            name=name,
            description=(method.__doc__ or "").strip(),
        )
        for name in names
    ]
