"""A Google ADK agent that asks Weirkey for access before touching infrastructure.

pip install 'weirkey[google-adk]'
WEIRKEY_API_URL=... WEIRKEY_TOKEN=<agent token> GOOGLE_API_KEY=... python agent.py "..."

For Vertex AI, set GOOGLE_GENAI_USE_VERTEXAI=TRUE, GOOGLE_CLOUD_PROJECT and
GOOGLE_CLOUD_LOCATION instead of GOOGLE_API_KEY.
"""

import asyncio
import sys

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.genai import types

from weirkey.google_adk import WEIRKEY_INSTRUCTIONS, weirkey_tools

agent = LlmAgent(
    name="ops", model="gemini-2.5-flash", instruction=WEIRKEY_INSTRUCTIONS, tools=weirkey_tools()
)


async def main() -> None:
    runner = InMemoryRunner(agent=agent, app_name="ops")
    session = await runner.session_service.create_session(app_name="ops", user_id="me")
    message = types.Content(role="user", parts=[types.Part(text=" ".join(sys.argv[1:]))])
    async for event in runner.run_async(user_id="me", session_id=session.id, new_message=message):
        if event.is_final_response() and event.content and event.content.parts:
            print(event.content.parts[0].text)


asyncio.run(main())
