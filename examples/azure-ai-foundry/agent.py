"""An Azure AI Foundry agent that asks Weirkey for access before touching infrastructure.

pip install 'weirkey[azure-ai-foundry]'
export FOUNDRY_PROJECT_ENDPOINT=https://<resource>.ai.azure.com/api/projects/<project>
WEIRKEY_API_URL=... WEIRKEY_TOKEN=<agent token> python agent.py "..."
"""

import os
import sys

from azure.ai.projects import AIProjectClient
from azure.ai.projects.models import PromptAgentDefinition
from azure.identity import DefaultAzureCredential

from weirkey.azure_ai_foundry import (
    WEIRKEY_INSTRUCTIONS,
    call_weirkey_tools,
    weirkey_function_tools,
)

with AIProjectClient(
    endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"], credential=DefaultAzureCredential()
) as project:
    agent = project.agents.create_version(
        agent_name="ops",
        definition=PromptAgentDefinition(
            model="gpt-4.1-mini", instructions=WEIRKEY_INSTRUCTIONS, tools=weirkey_function_tools()
        ),
    )
    try:
        with project.get_openai_client(agent_name=agent.name) as openai:
            conversation = openai.conversations.create()
            response = openai.responses.create(
                input=" ".join(sys.argv[1:]), conversation=conversation.id
            )
            while outputs := call_weirkey_tools(response.output):
                response = openai.responses.create(input=outputs, conversation=conversation.id)
            print(response.output_text)
    finally:
        # Each run adds a version, and Foundry caps how many an agent can have.
        project.agents.delete_version(agent_name=agent.name, agent_version=agent.version)
