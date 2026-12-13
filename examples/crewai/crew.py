"""A CrewAI agent that asks Weirkey for access before touching infrastructure.

pip install weirkey crewai
WEIRKEY_API_URL=... WEIRKEY_TOKEN=<agent token> OPENAI_API_KEY=... python crew.py "..."
"""

import sys

from crewai import Agent, Crew, Task

from weirkey.crewai import WEIRKEY_INSTRUCTIONS, weirkey_tools

ops = Agent(
    role="Ops engineer",
    goal="Make infrastructure changes only with access Weirkey has granted",
    backstory=WEIRKEY_INSTRUCTIONS,
    tools=weirkey_tools(),
)
task = Task(
    description=" ".join(sys.argv[1:]),
    expected_output="What you did, and the Weirkey request ID and status",
    agent=ops,
)
print(Crew(agents=[ops], tasks=[task]).kickoff().raw)
