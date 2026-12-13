"""A LlamaIndex agent that asks Weirkey for access before touching infrastructure.

pip install 'weirkey[llama-index]' llama-index-llms-openai
WEIRKEY_API_URL=... WEIRKEY_TOKEN=<agent token> OPENAI_API_KEY=... python agent.py "..."
"""

import asyncio
import sys

from llama_index.core.agent.workflow import FunctionAgent
from llama_index.llms.openai import OpenAI

from weirkey.llama_index import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = FunctionAgent(
    tools=weirkey_tools(), llm=OpenAI(model="gpt-4.1"), system_prompt=WEIRKEY_INSTRUCTIONS
)


async def main() -> None:
    print(await agent.run(" ".join(sys.argv[1:])))


asyncio.run(main())
