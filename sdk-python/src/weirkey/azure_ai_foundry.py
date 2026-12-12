"""Azure AI Foundry Agent Service function tools that let agents ask Weirkey for access.

Needs `weirkey[azure-ai-foundry]`. Foundry prompt agents call function tools on the client, so
your app runs Weirkey's tools and sends the results back:

    agent = project.agents.create_version(agent_name="ops", definition=PromptAgentDefinition(
        model=..., instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_function_tools()))
    response = openai.responses.create(input=..., conversation=conversation.id)
    while outputs := call_weirkey_tools(response.output):
        response = openai.responses.create(input=outputs, conversation=conversation.id)

The tools are the same as the MCP server's, defined in `weirkey.agent_tools`. API errors go
back to the model as `{"error": ...}` instead of stopping the agent. `get_credentials` writes
the kubeconfig to a private file on the machine running your app and returns only its path.
"""

import json
from collections.abc import Callable, Iterable
from typing import Any

from azure.ai.projects.models import FunctionTool

from weirkey.agent_tools import INSTRUCTIONS, AccessTools, description, parameters
from weirkey.client import Client, WeirkeyError

WEIRKEY_INSTRUCTIONS = INSTRUCTIONS

__all__ = ["WEIRKEY_INSTRUCTIONS", "call_weirkey_tools", "weirkey_function_tools"]


def _names(include: Iterable[str] | None) -> tuple[str, ...]:
    names = AccessTools.NAMES if include is None else tuple(include)
    if unknown := set(names) - set(AccessTools.NAMES):
        raise ValueError(f"unknown Weirkey tools: {', '.join(sorted(unknown))}")
    return names


def weirkey_function_tools(include: Iterable[str] | None = None) -> list[FunctionTool]:
    """Return Weirkey's tools as Foundry function tool definitions.

    `include` limits the tools by name, e.g. `["request_access", "check_request"]`.
    """
    return [
        FunctionTool(
            name=name,
            description=description(name),
            parameters={**parameters(name), "additionalProperties": False},
            strict=False,
        )
        for name in _names(include)
    ]


def _arguments(name: str, arguments: str | None) -> dict[str, Any]:
    # Checked before calling, so a bad argument can't fail after a request was submitted.
    args = json.loads(arguments or "{}")
    if not isinstance(args, dict):
        raise TypeError("arguments must be a JSON object")
    properties = parameters(name)["properties"]
    for key, value in list(args.items()):
        if key not in properties:
            raise TypeError(f"{name} has no parameter {key!r}")
        if value is None:
            del args[key]
        elif properties[key]["type"] == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{key} must be an integer")
        elif not isinstance(value, str):
            raise TypeError(f"{key} must be a string")
    return args


def call_weirkey_tools(
    output: Iterable[Any],
    make_client: Callable[[], Client] = Client,
    *,
    include: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Run the Weirkey function calls in a response's output.

    Returns one `function_call_output` item per call, to send back as the next input; an empty
    list means there were none. Calls to other functions are left for you to run.
    `make_client` builds a `weirkey.Client` per call; the default reads `WEIRKEY_API_URL` and
    `WEIRKEY_TOKEN`. Give the app an agent token, which the API never lets approve.
    """
    names = _names(include)
    tools = AccessTools(make_client)
    outputs = []
    for item in output:
        if getattr(item, "type", None) != "function_call" or item.name not in names:
            continue
        try:
            result: Any = getattr(tools, item.name)(**_arguments(item.name, item.arguments))
        except (WeirkeyError, ValueError, TypeError) as exc:
            result = {"error": f"Weirkey error: {exc}"}
        outputs.append(
            {
                "type": "function_call_output",
                "call_id": item.call_id,
                "output": json.dumps(result, default=str),
            }
        )
    return outputs
