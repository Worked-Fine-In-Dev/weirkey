"""Deploys a Google ADK agent with Weirkey's tools to Vertex AI Agent Engine.

pip install 'weirkey[google-adk]' 'google-cloud-aiplatform[agent_engines,adk]'
Store an agent token in Secret Manager, and give the service account below
roles/secretmanager.secretAccessor on it. Agent Engine puts the secret in WEIRKEY_TOKEN.

export GOOGLE_CLOUD_PROJECT=... GOOGLE_CLOUD_LOCATION=us-central1 STAGING_BUCKET=gs://...
export WEIRKEY_API_URL=https://weirkey.example.com WEIRKEY_SECRET=<secret name>
SERVICE_ACCOUNT=<email> python deploy.py
"""

import os

import vertexai
from google.adk.agents import LlmAgent
from google.cloud.aiplatform_v1.types import SecretRef
from vertexai import agent_engines

from weirkey.google_adk import WEIRKEY_INSTRUCTIONS, weirkey_tools

# get_credentials would write the kubeconfig inside Agent Engine, where no one can use it.
TOOLS = [
    "request_access",
    "check_request",
    "execute_change",
    "cancel_request",
    "list_my_requests",
    "list_systems",
]

agent = LlmAgent(
    name="ops",
    model="gemini-2.5-flash",
    instruction=WEIRKEY_INSTRUCTIONS,
    tools=weirkey_tools(include=TOOLS),
)

if __name__ == "__main__":
    vertexai.init(
        project=os.environ["GOOGLE_CLOUD_PROJECT"],
        location=os.environ["GOOGLE_CLOUD_LOCATION"],
        staging_bucket=os.environ["STAGING_BUCKET"],
    )
    remote = agent_engines.create(
        agent_engines.AdkApp(agent=agent),
        display_name="ops",
        requirements=["weirkey[google-adk]", "google-cloud-aiplatform[agent_engines,adk]"],
        env_vars={
            "WEIRKEY_API_URL": os.environ["WEIRKEY_API_URL"],
            "WEIRKEY_TOKEN": SecretRef(secret=os.environ["WEIRKEY_SECRET"], version="latest"),
        },
        service_account=os.environ["SERVICE_ACCOUNT"],
    )
    print(remote.resource_name)
