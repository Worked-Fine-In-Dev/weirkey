# Weirkey

**Your coding agent needs to restart a pod or read its logs. It asks, you approve, and its
access ends on its own.**

Weirkey is the control plane for AI-driven infrastructure operations. Agents and developers
ask in plain language. Deterministic OPA policy decides, and a second person approves when
needed. Weirkey then makes the approved change itself, or issues credentials that cover only
the approved objects and expire with the approval. Every step lands in a tamper-evident
evidence log.

[Try it in 5 minutes](quickstart.md){ .md-button .md-button--primary }
[How it works](concepts.md){ .md-button }
[Security model](security.md){ .md-button }

## Why

Agents are starting to change real infrastructure. Giving them standing credentials is unsafe,
and asking a human to do every change by hand defeats the point. Weirkey sits in between:

- **AI proposes, policy decides.** Model output is a suggestion, checked by OPA/Rego policy
  that you version like code.
- **Agents can't approve.** Not their own requests, not anyone's. Neither can the human they act for.
- **Narrow and short-lived.** Weirkey makes approved changes itself, or issues credentials
  that cover only the approved objects and expire with the approval.
- **Evidence by default.** Requests, proposals, decisions, approvals, changes and revocations
  are hash-chained, so tampering shows.

## Start with Kubernetes

The [quickstart](quickstart.md) runs the whole loop on your laptop with
[kind](https://kind.sigs.k8s.io/): an agent asks to restart a deployment, it can't approve its
own request, a second person approves, Weirkey restarts it, and the evidence log verifies.

- **Restarts and scaling** are done by Weirkey. The agent never holds cluster credentials.
- **Logs** come through a credential that reads only the named deployment's pods and stops
  working when the approval expires or is cancelled.

See the [Kubernetes guide](guides/kubernetes.md) for a real cluster.

## Works with

| | |
|---|---|
| [MCP server](guides/mcp.md) | Claude, Cursor and any MCP client |
| [Python SDK](guides/sdk-python.md) | Scripts and agent frameworks |
| [CLI](guides/cli.md) | Humans and any CI system |
| [Web UI](guides/web-ui.md) | Ask, approve and audit from a browser |
| [GitHub Action](guides/github-action.md) | Approval gate before a deploy step |
| [Slack](guides/slack.md) | Approve and deny from a channel |
| [TypeScript SDK](guides/sdk-typescript.md) | Node.js, Deno and Bun |
| [Backstage](guides/backstage.md) · [OIDC sign-in](guides/oidc.md) | Ask and approve as yourself, signed in with Backstage, Okta, Entra ID or Google |
| [Kubernetes](guides/kubernetes.md) | Restarts, scaling and scoped log access |
| [Terraform](guides/terraform.md) | Approved, plan-checked runs on your own Terraform runners |
| [Cloud resources](guides/cloud-controllers.md) | AWS, Azure and Google resources through ACK, ASO, Config Connector or Argo CD |
| [Pipelines](guides/pipelines.md) · [Agent frameworks](guides/agents.md) | Airflow, Argo, Kubeflow, Dagster, Prefect, Databricks, LangChain, CrewAI and more |

Weirkey is open source under Apache-2.0: `pip install weirkey-server`, the
`ghcr.io/worked-fine-in-dev/weirkey-server` image, or the Helm chart ([Install](deploy/install.md)).
