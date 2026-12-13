"""Amazon Bedrock Agents action group that lets agents ask Weirkey for access.

No extra dependencies. Deploy a Lambda function whose handler is
`weirkey.bedrock_agents.lambda_handler`, and give the agent an action group with that function
and `function_schema()` as its function details:

    bedrock_agent.create_agent_action_group(
        agentId=..., agentVersion="DRAFT", actionGroupName="weirkey",
        actionGroupExecutor={"lambda": function_arn}, functionSchema=function_schema(),
    )

The tools are the same as the MCP server's, defined in `weirkey.agent_tools`, except
`get_credentials`: the kubeconfig would be written inside the Lambda function, where the agent
can't use it. API errors go back to the model with REPROMPT instead of ending the session.
"""

import json
from collections.abc import Callable, Iterable
from typing import Any

from weirkey.agent_tools import INSTRUCTIONS, AccessTools, description, parameters
from weirkey.client import Client, WeirkeyError

WEIRKEY_INSTRUCTIONS = INSTRUCTIONS
TOOLS = tuple(n for n in AccessTools.NAMES if n != "get_credentials")

__all__ = ["TOOLS", "WEIRKEY_INSTRUCTIONS", "function_schema", "lambda_handler", "make_handler"]

Event = dict[str, Any]
Handler = Callable[[Event, Any], dict[str, Any]]


def _names(include: Iterable[str] | None) -> tuple[str, ...]:
    names = TOOLS if include is None else tuple(include)
    if "get_credentials" in names:
        raise ValueError("get_credentials would write the kubeconfig inside the Lambda function")
    if unknown := set(names) - set(TOOLS):
        raise ValueError(f"unknown Weirkey tools: {', '.join(sorted(unknown))}")
    return names


def function_schema(include: Iterable[str] | None = None) -> dict[str, Any]:
    """The action group's `functionSchema`. `include` limits the functions by name."""
    functions = []
    for name in _names(include):
        schema = parameters(name)
        functions.append(
            {
                "name": name,
                "description": description(name),
                "parameters": {
                    param: {
                        "type": details["type"],
                        "description": details["description"],
                        "required": param in schema["required"],
                    }
                    for param, details in schema["properties"].items()
                },
            }
        )
    return {"functions": functions}


def _arguments(name: str, event: Event) -> dict[str, Any]:
    types = {p: d["type"] for p, d in parameters(name)["properties"].items()}
    args: dict[str, Any] = {}
    for param in event.get("parameters") or []:
        key, value = param["name"], param["value"]
        if key not in types:
            raise ValueError(f"{name} has no parameter {key!r}")
        args[key] = int(value) if types[key] == "integer" else value
    return args


def make_handler(
    make_client: Callable[[], Client] = Client,
    *,
    include: Iterable[str] | None = None,
) -> Handler:
    """Return a Lambda handler for a Bedrock Agents action group.

    `make_client` builds a `weirkey.Client` per call; the default reads `WEIRKEY_API_URL` and
    `WEIRKEY_TOKEN`. Give the function an agent token, which the API never lets approve.
    `include` limits the functions it runs; use the same list as for `function_schema`.
    """
    names = _names(include)
    tools = AccessTools(make_client)

    def handler(event: Event, context: Any) -> dict[str, Any]:
        name = event.get("function")
        state: dict[str, str] = {}
        if name not in names:
            # Bedrock only calls functions in the action group's schema.
            result: Any = {"error": f"Weirkey has no function {name!r}"}
            state = {"responseState": "FAILURE"}
        else:
            try:
                result = getattr(tools, name)(**_arguments(name, event))
            except (WeirkeyError, ValueError) as exc:
                result = {"error": f"Weirkey error: {exc}"}
                state = {"responseState": "REPROMPT"}
        return {
            "messageVersion": "1.0",
            "response": {
                "actionGroup": event.get("actionGroup"),
                "function": name,
                "functionResponse": {
                    **state,
                    "responseBody": {"TEXT": {"body": json.dumps(result, default=str)}},
                },
            },
            "sessionAttributes": event.get("sessionAttributes") or {},
            "promptSessionAttributes": event.get("promptSessionAttributes") or {},
        }

    return handler


lambda_handler = make_handler()
