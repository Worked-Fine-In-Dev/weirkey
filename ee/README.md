# Weirkey Enterprise

Features in this directory are licensed under [ee/LICENSE](LICENSE), not the Apache License
that covers the rest of the repository. They need a Weirkey Enterprise subscription for
production use.

## What is free and what is paid

The rule: everything one team needs to use Weirkey safely is free. Features an organization
needs to run it at scale and pass audits are in Enterprise.

| Area | Community (Apache-2.0) | Enterprise (this directory) |
|---|---|---|
| Requests | Plain-language intake, scoping, API, CLI, SDKs, MCP server | |
| Policy | OPA policy engine and starter policy packs | Compliance policy packs, such as finance |
| Approvals | Slack, CLI, API and Backstage approvals; requesters and agents can never approve their own requests | Multi-step approval chains, approver groups, delegation |
| Access | Short-lived scoped credentials, revocation, all executors and runners | |
| Integrations | CI/CD, GitOps, cloud controllers, ML pipelines, agent frameworks and platforms | Ticketing (ServiceNow, Jira) |
| Identity | API tokens, Slack, Backstage and OIDC sign-in | SAML sign-in, SCIM provisioning |
| Roles | Admin, approver, requester, agent tokens | Fine-grained RBAC: roles per team and per system |
| Evidence | Tamper-evident (HMAC-chained) evidence log for every request, `weirkey verify` | Evidence signed with keys held outside Weirkey (KMS, HSM), retention and write-once storage, export to SIEMs, compliance reports |
| Operations | Helm chart, container images | Central management of several Weirkey deployments |

Everything in the Enterprise column is planned; none of it is built yet.

## Rules for this directory

- Nothing outside `ee/` may import from `ee/`. The Python package here will be `weirkey_ee`,
  and CI fails if code outside `ee/` imports it (ruff rule `TID251`).
- Moving a feature from the Community column to Enterprise needs a public issue first.
