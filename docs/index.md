# Weirkey

**Let AI agents change production without handing them your credentials.**

Your agent asks in plain language: restart a pod, apply a Terraform plan, create a bucket.
Policy checks it, a teammate approves, and Weirkey makes the change or hands out access that
ends on its own. The evidence log shows who asked, who approved and what ran.

[Try it in 5 minutes](quickstart.md){ .md-button .md-button--primary }
[How it works](concepts.md){ .md-button }
[Production use cases](use-cases/index.md){ .md-button }
[Security model](security.md){ .md-button }
[Star on GitHub](https://github.com/Worked-Fine-In-Dev/weirkey){ .md-button }

![An agent asks to restart a deployment, can't approve its own request, a second person approves, Weirkey restarts it and the evidence log verifies](assets/demo.gif)

## Is Weirkey for you?

You run Kubernetes, you're starting to let coding agents near staging or production, and you
don't want to hand them a kubeconfig. You want each change asked for, checked by policy,
approved by a person when it matters, and on the record afterwards. Need interactive shells or
a secrets store instead? See [How it compares](compare.md).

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

## Connect your agent

With an agent token from `weirkey actors add my-agent --kind agent --owner <your actor id>`
(omit `--owner` for an org-owned service agent, or authenticate via [Workload OIDC](guides/oidc.md#workload-oidc-for-ai-agents-and-ci)),
add Weirkey to Claude Code:

```bash
claude mcp add weirkey --env WEIRKEY_TOKEN=<agent token> -- uvx --from 'weirkey[mcp]' weirkey mcp
```

Cursor, Claude Desktop and other MCP clients: see the [MCP guide](guides/mcp.md). The agent can
ask and wait for a decision, but it has no way to approve.

## Works with

| | |
|---|---|
| [MCP server](guides/mcp.md) | Claude Code, Cursor, Codex, Windsurf, VS Code, Claude Desktop and any MCP client |
| [Agent frameworks](guides/agents.md) | LangChain, OpenAI Agents SDK, Microsoft Agent Framework, Google ADK, CrewAI, LlamaIndex and any HTTP/SDK AI |
| [Managed agent platforms](guides/agents.md#managed-agent-platforms) | Amazon Bedrock Agents, Azure AI Foundry, Vertex AI Agent Engine and vendor SaaS AI (e.g. Datadog Bits AI) |
| [Python SDK](guides/sdk-python.md) · [TypeScript SDK](guides/sdk-typescript.md) | Scripts and services in Python, Node.js, Deno and Bun |
| [CLI](guides/cli.md) | Humans, coding agents and any CI system |
| [Web UI](guides/web-ui.md) | Ask, approve and audit from a browser |
| [Slack](guides/slack.md) | Approve and deny from a channel |
| [Backstage](guides/backstage.md) | Ask from Backstage and self-service IDPs |
| [OIDC & Workload OIDC](guides/oidc.md) | Okta, Entra ID, Google, Auth0, PingOne, Keycloak, Cognito (human sign-in) + federated Workload OIDC JWTs for AI agents & CI |
| [GitHub Action](guides/github-action.md) | Approval gate before a deploy step |
| [AI intake](guides/intake.md) | Built-in rules, or any OpenAI-compatible model |
| [Policy](guides/policy.md) | Open Policy Agent |
| [Kubernetes](guides/kubernetes.md) | Restarts, scaling and scoped log access on existing clusters |
| [GitOps apps](guides/gitops.md) | Argo CD Applications (Helm, Kustomize, YAML) and Flux `HelmRelease` & `Kustomization` |
| [Terraform](guides/terraform.md) | Approved, plan-checked runs on HCP Terraform, Spacelift, Atlantis, Flux, or your CI/CD: GitHub Actions, GitLab CI, Azure DevOps, Jenkins, Bitbucket Pipelines, CircleCI, AWS CodeBuild, Google Cloud Build, Buildkite, TeamCity, Tekton, Argo Workflows or Harness |
| [Cloud resources](guides/cloud-controllers.md) | AWS, Azure and Google resources through ACK, ASO, Config Connector, Crossplane or Argo CD (including existing CRDs via `config.managed_labels`) |
| [Pipelines](guides/pipelines.md) | Airflow, Argo Workflows, Kubeflow, Databricks, Dagster, Prefect, Azure ML, SageMaker and Vertex AI Pipelines |

Weirkey is open source under Apache-2.0: the `ghcr.io/worked-fine-in-dev/weirkey-server`
image, the Helm chart, or `weirkey-server` from PyPI with each release's hashed requirements file
([Install](deploy/install.md)).

## Get involved

Trying Weirkey? [Tell us what you're using it for](https://github.com/Worked-Fine-In-Dev/weirkey/issues/new?template=trying-weirkey.yml).
Questions go to [Discussions](https://github.com/Worked-Fine-In-Dev/weirkey/discussions), and
[good first issues](https://github.com/Worked-Fine-In-Dev/weirkey/labels/good%20first%20issue)
are a place to start contributing.
