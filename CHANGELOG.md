# Changelog

Notable changes to Weirkey. Each release's GitHub page lists every pull request. Versions follow
[Semantic Versioning](https://semver.org/); before 1.0, a minor version can include breaking
changes, which are listed in an upgrade guide.

## Unreleased

- `WEIRKEY_CONNECTORS` (Helm: `connectors:`) loads only the connectors an installation lists.
  If it is unset, every connector loads as before and the server logs a warning.
  `weirkey-server connectors` and `GET /v1/connectors` (admins only) show what is loaded. See
  [Choose connectors](docs/deploy/connectors.md).
- Web UI: an open request's details now update when you refresh, act on it, or cancel it.
- **Breaking:** Backstage sign-in needs `WEIRKEY_BACKSTAGE_PROXY_SECRET`. Weirkey accepts a
  Backstage user token only when the `X-Weirkey-Proxy` header carries that secret, which
  Backstage's `/weirkey` proxy endpoint sets in its `headers`. Backstage sends the same token to
  other proxy targets and backend plugins, and without this check any of them could replay it to
  Weirkey. The server refuses to start with only one of `WEIRKEY_BACKSTAGE_AUTH_URL` and
  `WEIRKEY_BACKSTAGE_PROXY_SECRET` set. See the [Backstage plugin](backstage-plugin/README.md).

## 0.3.0 - 2026-12-15

- A web UI at `/ui/` to ask, approve and audit from a browser.
- The quickstart says a second person approves.

## 0.2.3 - 2026-12-14

- Release hardening: environment-gated GHCR pushes, attestations checked against the signing
  workflow, and the MCP Registry listing published as `com.weirkey/weirkey`.

## 0.2.2 - 2026-12-13

First complete 0.2 release. 0.2.0 and 0.2.1 stopped partway through publishing; use 0.2.2.
Read [Upgrading to 0.2](docs/upgrading.md) before upgrading a 0.1 deployment.

- **Terraform:** approved, plan-checked runs on your own runners: HCP Terraform, Spacelift,
  Atlantis, GitHub Actions, GitLab CI, Azure DevOps, Jenkins, Bitbucket Pipelines, CircleCI,
  AWS CodeBuild, Google Cloud Build, Buildkite, TeamCity, Tekton, Argo Workflows, Harness and
  Flux's Tofu Controller. Each run is bound to per-run keys.
- **Cloud resources:** AWS, Azure and Google resources through ACK, ASO and Config Connector,
  with an optional GitOps mode for Argo CD.
- **Sign-in:** OIDC (Okta, Entra ID, Google) and `weirkey login`.
- **SDKs and integrations:** a TypeScript SDK, a Backstage plugin, tools for agent frameworks
  (OpenAI Agents SDK, LangChain, CrewAI, LlamaIndex, Google ADK, Microsoft Agent Framework and
  others) and pipeline steps (Airflow, Argo Workflows, Kubeflow, Dagster, Prefect, Databricks
  and others).
- **API tokens** expire, show when they were last used, and are revoked when the sign-in that
  minted them is relinked.
- **Docs site** and a 5-minute quickstart.
- **Security fixes:**
  - Whoever issued a token or linked a sign-in can't approve requests made with it,
    traced through every admin in the chain.
  - Disabling a person cuts off the agents they own.
  - The evidence chain's head is authenticated, so removing the newest events is detected.
  - The starter policy requires approval for Terraform runs in production.
  - The Helm chart mints tokens only in a dedicated access namespace, and patches only named
    deployments.
  - Tighter checks on Config Connector and ASO specs, and a size cap on Flux plans.

## 0.1.1 - 2026-12-12

- Listings on the MCP Registry, Artifact Hub and Docker Hub.

## 0.1.0 - 2026-12-12

First release.

- The API, data model and hash-chained evidence log.
- OPA policy with a starter Rego pack.
- AI intake that turns request text into a proposed scope.
- Approvals from the CLI and Slack.
- Kubernetes: Weirkey restarts and scales deployments itself, and issues short-lived,
  request-scoped credentials for logs.
- The Python SDK and CLI, and `weirkey mcp`, an MCP server for agents.
- The CI approval gate: `weirkey gate` and a GitHub Action.
- A Helm chart with an OPA sidecar.
