"""A LangChain agent that asks Weirkey for access before touching infrastructure.

pip install 'weirkey[langchain]' langchain langchain-<provider>
WEIRKEY_API_URL=... WEIRKEY_TOKEN=<agent token> MODEL=<provider>:<model> python agent.py "..."
"""

import os
import sys

from langchain.agents import create_agent

from weirkey.langchain_tools import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = create_agent(os.environ["MODEL"], tools=weirkey_tools(), system_prompt=WEIRKEY_INSTRUCTIONS)
result = agent.invoke({"messages": [{"role": "user", "content": " ".join(sys.argv[1:])}]})
print(result["messages"][-1].content)
