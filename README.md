<img src="https://raw.githubusercontent.com/Worked-Fine-In-Dev/weirkey/main/docs/assets/logo.png" alt="Weirkey logo" width="96" height="96">

# Weirkey

**Your coding agent needs to restart a pod or read its logs. It asks, you approve, and its
access ends on its own.**

Weirkey is the control plane for AI-driven infrastructure operations. Agents and developers
ask in plain language. Deterministic OPA policy decides, and a second person approves when
needed. Weirkey then restarts the deployment itself, or issues a Kubernetes credential that
covers only the approved pods and expires with the approval. Every step lands in a
tamper-evident evidence log.

**[Documentation](https://worked-fine-in-dev.github.io/weirkey/)** ·
**[5-minute quickstart](docs/quickstart.md)** ·
[How it works](docs/concepts.md) ·
[Security model](docs/security.md) ·
[Install](docs/deploy/install.md)

> Status: 0.3. Kubernetes is the place to start. Terraform runs, cloud resources (AWS, Azure,
> Google), the CI gate, Slack, Backstage, OIDC sign-in, the web UI, the Python and TypeScript
> SDKs, the MCP server and pipeline and agent-framework integrations also work today. Upgrading
> from 0.1? Read [Upgrading to 0.2](docs/upgrading.md) first. See the [changelog](CHANGELOG.md)
> and the [roadmap](#roadmap).

```
ask (text) ──► scope ──► policy decision ──► approval (if required) ──► approved ──► executed / credentials ──► revoked
   │             │              │                     │                     │             │              │
   └─────────────┴──────────────┴─────────────── evidence log (hash-chained) ┴─────────────┴──────────────┘
```

## Try it

Needs [uv](https://docs.astral.sh/uv/getting-started/installation/), `curl` and `openssl`.

```bash
cd "$(mktemp -d)"   # a new database each time: it is signed with this run's evidence key
export WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=$(openssl rand -hex 32)
export WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
uvx weirkey-server > weirkey.log 2>&1 &
curl -sSf --retry 120 --retry-delay 1 --retry-connrefused localhost:8000/healthz || tail weirkey.log   # the first run downloads it
export WEIRKEY_TOKEN=$WEIRKEY_BOOTSTRAP_ADMIN_TOKEN
uvx weirkey systems add staging-cluster --kind kubernetes --environment staging
uvx weirkey ask "restart the payments deployment in staging"
```

The [quickstart](docs/quickstart.md) continues from here: an agent asks, a different human
approves, the evidence is verified, and the change is made on a local kind cluster.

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
| [How it works](docs/concepts.md) | Request flow, statuses and guardrails |
| [AI intake](docs/guides/intake.md) · [Policy](docs/guides/policy.md) | How scopes are proposed and decided |
| [MCP server](docs/guides/mcp.md) · [Python SDK](docs/guides/sdk-python.md) · [CLI](docs/guides/cli.md) | Connect agents, scripts and people |
| [GitHub Action](docs/guides/github-action.md) · [Slack](docs/guides/slack.md) | CI gate and chat approvals |
| [Kubernetes executor](docs/guides/kubernetes.md) | Restarts, scaling and scoped log access |
| [Terraform executor](docs/guides/terraform.md) | Hand approved, plan-checked runs to HCP Terraform, Spacelift, Atlantis, CI/CD or Flux |
| [Cloud resources](docs/guides/cloud-controllers.md) | AWS, Azure and Google resources through ACK, ASO, Config Connector or Argo CD |
| [Pipelines](docs/guides/pipelines.md) · [Agent frameworks](docs/guides/agents.md) | Ask for access from Airflow, Argo, Kubeflow, Databricks, cloud ML pipelines and agent frameworks |
| [Web UI](docs/guides/web-ui.md) · [TypeScript SDK](docs/guides/sdk-typescript.md) · [Backstage](docs/guides/backstage.md) · [OIDC sign-in](docs/guides/oidc.md) | More ways in, and signing in with Okta, Entra ID or Google |
| [Install](docs/deploy/install.md) · [Choose connectors](docs/deploy/connectors.md) · [Configuration](docs/reference/configuration.md) · [API](docs/reference/api.md) | Run it for your team, with only the integrations you use |
| [Upgrading to 0.2](docs/upgrading.md) | Breaking changes since 0.1 |
| [Development](docs/development.md) · [Releasing](docs/releasing.md) | Work on Weirkey |

## Roadmap

1. Core API, data model, evidence log — *done*
2. OPA policy engine + starter Rego pack — *done*
3. AI intake: plain language → scoped request, with a no-LLM stub — *done*
4. Slack approvals and CLI — *done*
5. Kubernetes executor with short-lived, scoped ServiceAccount tokens — *done*
6. Python and TypeScript SDKs, MCP server, Helm chart and release pipeline — *done*
7. CI/CD gate: GitHub Action and `weirkey gate` — *done*
8. Terraform executor that hands approved, plan-checked runs to your Terraform runner — *done*
9. Backstage plugin and OIDC sign-in (Okta, Entra ID, Google) — *done*
10. Cloud resources through ACK, ASO, Config Connector and Argo CD — *done*
11. Pipeline and agent-framework integrations — *done*
12. Thin web UI — *done*

## License

[Apache License 2.0](LICENSE), except files under `ee/`, which use the
[Weirkey Enterprise License](ee/LICENSE). [ee/README.md](ee/README.md) lists which features are
free and which are Enterprise. Contributions need the [CLA](CLA.md), plus the
[corporate CLA](CCLA.md) if your employer owns your work; see
[CONTRIBUTING.md](CONTRIBUTING.md). "Weirkey" is a trademark of Worked Fine In Dev LLC
([TRADEMARKS.md](TRADEMARKS.md)).
