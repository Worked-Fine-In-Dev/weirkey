"""Adds Weirkey as an action group to an existing Amazon Bedrock agent.

1. Store an agent token in AWS Secrets Manager.
2. Build a Lambda zip with `pip install 'weirkey[aws]' -t build/` and deploy it with handler
   `weirkey.bedrock_agents.lambda_handler`, a 15-minute timeout and these variables:
   WEIRKEY_API_URL=https://weirkey.example.com and WEIRKEY_TOKEN_SECRET=<the secret's ARN>.
   Its role needs secretsmanager:GetSecretValue on that secret.
3. AGENT_ID=... FUNCTION_ARN=... python deploy.py
4. Add WEIRKEY_INSTRUCTIONS to the agent's instructions.
"""

import os

import boto3

from weirkey.bedrock_agents import function_schema

agent_id = os.environ["AGENT_ID"]
function_arn = os.environ["FUNCTION_ARN"]
bedrock = boto3.client("bedrock-agent")
agent = bedrock.get_agent(agentId=agent_id)["agent"]

# Only this agent may call the function.
boto3.client("lambda").add_permission(
    FunctionName=function_arn,
    StatementId=f"bedrock-agent-{agent_id}",
    Action="lambda:InvokeFunction",
    Principal="bedrock.amazonaws.com",
    SourceArn=agent["agentArn"],
)
bedrock.create_agent_action_group(
    agentId=agent_id,
    agentVersion="DRAFT",
    actionGroupName="weirkey",
    description="Ask Weirkey for infrastructure access.",
    actionGroupExecutor={"lambda": function_arn},
    functionSchema=function_schema(),
)
bedrock.prepare_agent(agentId=agent_id)
