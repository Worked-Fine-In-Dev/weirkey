"""An OpenAI Agents SDK agent that asks Weirkey for access before touching infrastructure.

pip install 'weirkey[openai-agents]'
WEIRKEY_API_URL=... WEIRKEY_TOKEN=<agent token> OPENAI_API_KEY=... python agent.py "..."
"""

import sys

from agents import Agent, Runner

from weirkey.openai_agents import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = Agent(name="ops", instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools())
print(Runner.run_sync(agent, " ".join(sys.argv[1:])).final_output)
