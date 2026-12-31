<img src="https://raw.githubusercontent.com/Worked-Fine-In-Dev/weirkey/main/docs/assets/logo.png" alt="Weirkey logo" width="96" height="96">

[![PyPI](https://img.shields.io/pypi/v/weirkey-server?label=weirkey-server)](https://pypi.org/project/weirkey-server/)
[![CI](https://github.com/Worked-Fine-In-Dev/weirkey/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Worked-Fine-In-Dev/weirkey/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![MCP Registry](https://img.shields.io/badge/MCP_Registry-com.weirkey%2Fweirkey-6f42c1)](https://registry.modelcontextprotocol.io)
[![GitHub stars](https://img.shields.io/github/stars/Worked-Fine-In-Dev/weirkey?style=social)](https://github.com/Worked-Fine-In-Dev/weirkey/stargazers)

# Weirkey

**Let AI agents change production without handing them your credentials.**

Your agent asks in plain language: restart a pod, apply a Terraform plan, create a bucket.
Policy checks it, a teammate approves, and Weirkey makes the change or hands out access that
ends on its own. The evidence log shows who asked, who approved and what ran.

**[Documentation](https://worked-fine-in-dev.github.io/weirkey/)** ·
**[5-minute quickstart](docs/quickstart.md)** ·
[How it works](docs/concepts.md) ·
[Production use cases](docs/use-cases/index.md) ·
[How it compares](docs/compare.md) ·
[Security model](docs/security.md) ·
[Install](docs/deploy/install.md)

<img src="https://raw.githubusercontent.com/Worked-Fine-In-Dev/weirkey/main/docs/assets/demo.gif" alt="An agent asks to restart a deployment, can't approve its own request, a second person approves, Weirkey restarts it and the evidence log verifies" width="720">

If Weirkey looks useful, a ⭐ helps other platform teams find it.

## Is Weirkey for you?

You run Kubernetes, you're starting to let coding agents (Claude Code, Cursor, your own) near
staging or production, and you don't want to hand them a kubeconfig. You want each change asked
for, checked by policy, approved by a person when it matters, and on the record afterwards.

Not a fit if you need interactive shells or session recording for people (use an access proxy
such as Teleport), or a secrets store (use Vault). See [How it compares](docs/compare.md).

> Status: 0.5. Kubernetes is the place to start. GitOps app deploys (Argo CD, Flux), Terraform
> runs, cloud resources (AWS, Azure, Google), the CI gate, Slack, Backstage, OIDC sign-in, the web
> UI, the Python and TypeScript SDKs, the MCP server and pipeline and agent-framework integrations
> also work today. Upgrading from an earlier version? Read [Upgrading](docs/upgrading.md) first.
> See the [changelog](CHANGELOG.md) and the [roadmap](#roadmap).

```
ask (text) ──► scope ──► policy decision ──► approval (if required) ──► approved ──► executed / credentials ──► revoked
   │             │              │                     │                     │             │              │
   └─────────────┴──────────────┴─────────────── evidence log (hash-chained) ┴─────────────┴──────────────┘
```

## Try it

Needs [uv](https://docs.astral.sh/uv/getting-started/installation/), [GitHub CLI](https://cli.github.com/) (`gh`), `curl` and `openssl`.

```bash
cd "$(mktemp -d)"   # a new database each time: it is signed with this run's evidence key
export WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=$(openssl rand -hex 32)
export WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
WEIRKEY_VERSION=0.5.0
curl -fsSLO https://github.com/Worked-Fine-In-Dev/weirkey/releases/download/v$WEIRKEY_VERSION/weirkey-server-requirements.txt   # exact, hashed versions
gh attestation verify weirkey-server-requirements.txt --repo Worked-Fine-In-Dev/weirkey \
    --signer-workflow Worked-Fine-In-Dev/weirkey/.github/workflows/release.yml \
    --source-ref "refs/tags/v$WEIRKEY_VERSION" \
  && uv venv -q --python '>=3.12' && uv pip install -q --require-hashes -r weirkey-server-requirements.txt
.venv/bin/weirkey-server > weirkey.log 2>&1 &
curl -sSf --retry 120 --retry-delay 1 --retry-connrefused localhost:8000/healthz || tail weirkey.log
export WEIRKEY_TOKEN=$WEIRKEY_BOOTSTRAP_ADMIN_TOKEN
uvx weirkey systems add staging-cluster --kind kubernetes --environment staging
uvx weirkey ask "restart the payments deployment in staging"
```

The [quickstart](docs/quickstart.md) continues from here: an agent asks, a different human
approves, the evidence is verified, and the change is made on a local kind cluster.

## Connect your agent

Create an agent token (`weirkey actors add my-agent --kind agent --owner <your actor id>`, or omit
`--owner` for an org-owned service agent; agents can also authenticate with [Workload OIDC](docs/guides/oidc.md#workload-oidc-for-ai-agents-and-ci)), then
for Claude Code:

```bash
claude mcp add weirkey --env WEIRKEY_TOKEN=<agent token> -- uvx --from 'weirkey[mcp]' weirkey mcp
```

For Cursor, Claude Desktop or Windsurf, add [examples/mcp/mcp.json](examples/mcp/mcp.json) to the
client's MCP config. Then ask the agent to "restart the payments deployment in staging". It can
ask and wait, but it has no way to approve. See the [MCP guide](docs/guides/mcp.md).

## Guarantees

- **AI proposes, policy decides.** Model output is an untrusted suggestion; OPA/Rego policy
  decides, and both are recorded separately.
- **Agents can't approve.** Neither can the requester, the human an agent acts for, or its owner.
- **Narrow and short-lived.** Weirkey makes approved changes itself, or issues credentials that
  cover only the approved objects and expire with the approval.
- **Tamper-evident evidence.** Every step is an HMAC-chained event; `weirkey verify` re-walks it.

## Docs

| | |
|---|---|
| [Quickstart](docs/quickstart.md) | Run it and walk a request end to end in 5 minutes |
| [How it compares](docs/compare.md) | Kubernetes RBAC, Vault, Teleport, and giving the agent a kubeconfig |
| [How it works](docs/concepts.md) | Request flow, statuses and guardrails |
| [AI intake](docs/guides/intake.md) · [Policy](docs/guides/policy.md) | How scopes are proposed and decided |
| [MCP server](docs/guides/mcp.md) · [Python SDK](docs/guides/sdk-python.md) · [CLI](docs/guides/cli.md) | Connect agents, scripts and people |
| [GitHub Action](docs/guides/github-action.md) · [Slack](docs/guides/slack.md) | CI gate and chat approvals |
| [Kubernetes executor](docs/guides/kubernetes.md) | Restarts, scaling and scoped log access |
| [GitOps apps](docs/guides/gitops.md) | Argo CD Applications (Helm, Kustomize, YAML) and Flux `HelmRelease` & `Kustomization` |
| [Terraform executor](docs/guides/terraform.md) | Hand approved, plan-checked runs to HCP Terraform, Spacelift, Atlantis, CI/CD or Flux |
| [Cloud resources](docs/guides/cloud-controllers.md) | AWS, Azure and Google resources through ACK, ASO, Config Connector, Crossplane or Argo CD |
| [Pipelines](docs/guides/pipelines.md) · [Agent frameworks](docs/guides/agents.md) | Ask for access from Airflow, Argo, Kubeflow, Databricks, cloud ML pipelines and agent frameworks |
| [Web UI](docs/guides/web-ui.md) · [TypeScript SDK](docs/guides/sdk-typescript.md) · [Backstage](docs/guides/backstage.md) · [OIDC sign-in](docs/guides/oidc.md) | More ways in, and signing in with your identity provider |
| [Install](docs/deploy/install.md) · [Choose connectors](docs/deploy/connectors.md) · [Configuration](docs/reference/configuration.md) · [API](docs/reference/api.md) | Run it for your team, with only the integrations you use |
| [Upgrading](docs/upgrading.md) | Breaking changes in each version |
| [Development](docs/development.md) · [Releasing](docs/releasing.md) | Work on Weirkey |

## Roadmap

Shipped: the core API and evidence log, OPA policy, AI intake, Slack and CLI approvals, the
Kubernetes executor, GitOps app connectors (Argo CD and Flux), Python and TypeScript SDKs, the MCP
server, the Helm chart, the CI gate, Terraform runs, Backstage, OIDC sign-in, cloud resources,
pipeline and agent-framework integrations, and the web UI. See the [changelog](CHANGELOG.md).

Next, driven by what users ask for. 👍 the [roadmap issues](https://github.com/Worked-Fine-In-Dev/weirkey/labels/roadmap)
you need, or [open one](https://github.com/Worked-Fine-In-Dev/weirkey/issues/new/choose):

- Risk-based approval rules, such as two approvers for production or deletes
- Rolling back an executed change as a new, approved request
- More policy packs for regulated teams

## Community

- **Trying Weirkey?** [Tell us what you're using it for](https://github.com/Worked-Fine-In-Dev/weirkey/issues/new?template=trying-weirkey.yml).
  Early users shape the roadmap.
- **Questions and ideas:** [GitHub Discussions](https://github.com/Worked-Fine-In-Dev/weirkey/discussions).
- **Bugs:** [issues](https://github.com/Worked-Fine-In-Dev/weirkey/issues). Security problems go
  through [SECURITY.md](SECURITY.md).
- **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md) and
  [good first issues](https://github.com/Worked-Fine-In-Dev/weirkey/labels/good%20first%20issue).

## License

[Apache License 2.0](LICENSE), except files under `ee/`, which use the
[Weirkey Enterprise License](ee/LICENSE). [ee/README.md](ee/README.md) lists which features are
free and which are Enterprise. Contributions need the [CLA](CLA.md), plus the
[corporate CLA](CCLA.md) if your employer owns your work; see
[CONTRIBUTING.md](CONTRIBUTING.md). "Weirkey" is a trademark of Worked Fine In Dev LLC
([TRADEMARKS.md](TRADEMARKS.md)).
