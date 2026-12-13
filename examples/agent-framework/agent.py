"""A Microsoft Agent Framework agent that asks Weirkey for access before touching infrastructure.

pip install 'weirkey[agent-framework]' agent-framework-openai
WEIRKEY_API_URL=... WEIRKEY_TOKEN=<agent token> OPENAI_API_KEY=... OPENAI_CHAT_MODEL=... \\
    python agent.py "..."

For Azure OpenAI, set AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_CHAT_MODEL instead.
"""

import asyncio
import sys

from agent_framework import Agent
from agent_framework.openai import OpenAIChatClient

from weirkey.agent_framework import WEIRKEY_INSTRUCTIONS, weirkey_tools


async def main() -> None:
    agent = Agent(OpenAIChatClient(), instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())
    print((await agent.run(" ".join(sys.argv[1:]))).text)


asyncio.run(main())
