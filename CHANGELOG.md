# Changelog

Notable changes to Weirkey. Each release's GitHub page lists every pull request. Versions follow
[Semantic Versioning](https://semver.org/); before 1.0, a minor version can include breaking
changes, which are listed in an upgrade guide.

## 0.5.0 - 2026-12-30

Read [Upgrading](docs/upgrading.md#upgrading-to-05) before upgrading.

- **Org-owned and transferable AI agents:** `owner_id` on `agent` actors is now optional, supporting shared or vendor-owned AI (observability AI, CI/CD bots, IDP assistants) with no single human owner, while keeping human-owned agents (`on_behalf_of_id` and offboarding auto-disable) unchanged. Admins can assign, transfer, or clear agent ownership via `PATCH /v1/actors/{id}`, `weirkey actors update --owner` / `--clear-owner`, and the Python and TypeScript SDKs. Changing or clearing an agent's human owner revokes its existing static API tokens.
- **Federated Workload OIDC for agents:** set `WEIRKEY_WORKLOAD_OIDC_ISSUERS` (JSON array of `https://` issuers with `name`, `issuer`, `audience`, and optional `jwks_uri`) and link `agent` actors via `external_id: workload:<name>:<sub>` so GitHub Actions, Kubernetes projected service-account tokens, SPIFFE/SPIRE, cloud workload identities, and vendor AI can authenticate with short-lived asymmetric JWTs (`RS*`, `ES*`, `PS*`, `EdDSA`) instead of static API tokens. Coexists with human OIDC, Backstage, and static tokens, including safe shared-issuer discovery outage fallback.
- **Standalone Argo CD and Flux GitOps app connectors:** added `argocd` (`argocd.sync`, `argocd.rollback`) and `flux` (`flux.reconcile`, `flux.suspend`, `flux.resume`) connectors on allowlisted applications and resources, with preflight checks, dry-run validation, cancellation handling, and dedicated Helm chart RBAC (`rbac.argoNamespaces`, `rbac.fluxApps`).
- **Configurable `managed_labels` and cloud-controller adoption boundaries:** `ack`, `aso`, `kcc`, and `crossplane` systems accept optional `config.managed_labels` (defaulting to `{"app.kubernetes.io/managed-by": "weirkey"}`) so enterprises can adopt existing CRDs without relabeling. Validated fail-fast at `POST /v1/systems`, preserved across GitOps merges, and paired with existing-object adoption boundary checks across all four controllers (ACK `services.k8s.aws/*` account/region/adoption annotations, ASO `arm_scopes`/`owner.armId`/`azureName`, KCC project/folder/org/`resourceID`, and Crossplane `providerConfigRef`/`compositionRef`).
- **Policy knobs (breaking default):** scaling to `0` replicas now requires human approval by default (`min_auto_replicas := 1`), `scale_within_limit` requires integer replicas, and optional `allow_prod_read_by_agents` and `max_auto_resources` policy knobs were added in `policies/weirkey/decision.rego`.
- **Security hardening:**
  - Startup check rejects a wrong `WEIRKEY_EVIDENCE_KEY` against the existing evidence chain (and validates under table lock in the head-MAC migration).
  - Primary-key row locking (`_lock_actors` / `for_update=True`) across `create_actor`, `update_actor`, `rotate_my_token`, `create_token`, and `revoke_actor_tokens` prevents PostgreSQL deadlocks and token revocation/issuance races.
  - Terraform `show` and `apply` read the exact plan bytes Weirkey hashed (closing plan-file TOCTOU) and report unsealed plans before exiting.
  - Scope parameter names are restricted to identifier-like names in the API and OpenAPI schema and quoted in UI displays.
- **Documentation and CI:** added the master enterprise AI architecture flowchart and 8 production use-case subpages under `docs/use-cases/`, updated all guides for coding agents, vendor AI, IDPs, workload OIDC, and `managed_labels`, and added a lightweight `docs-tests` CI job so docs-only PRs skip the full database test matrix.

## 0.4.0 - 2026-12-22

Read [Upgrading](docs/upgrading.md#upgrading-to-04) before upgrading: this release has breaking
changes.

- The [quickstart](docs/quickstart.md) needs no Docker or identity provider until its optional
  Kubernetes step: its admins sign in with enrolled tokens (`WEIRKEY_ALLOW_ENROLLED_TOKENS=true`,
  for the trial only), and a last step points your team to OIDC and the trial Keycloak realm.
- **Breaking, security fix:** a token minted with `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`, directly or
  with a token it minted, through no sign-in, can't link sign-ins (`external_id` on
  `POST /v1/actors` or `PATCH /v1/actors/{id}`), even its own: only the bootstrap admin links
  them with the bootstrap token, or an admin through a sign-in. The bootstrap admin's tokens
  can't be revoked (`DELETE /v1/actors/{id}/tokens`) or the admin disabled through the API;
  change or unset the variable instead. It also counts as a controller while any token it
  minted through no sign-in still works, not only its own. Before, sign-ins two admins it
  created linked with those tokens looked independent once the token was unset, and revoking
  or disabling the bootstrap admin through the API stopped it counting while the tokens it
  minted kept working, so whoever held the bootstrap token could set up a requester and an
  approver and approve their own request; see [Upgrading](docs/upgrading.md#approvals).
- Admins can sign in without OIDC until a team's identity provider is ready, if
  `WEIRKEY_ALLOW_ENROLLED_TOKENS=true` (off by default): each makes a token with
  `weirkey token new`, and an admin enrolls only its SHA-256 with
  `weirkey actors add NAME --token-sha256`. Enrolled tokens survive unsetting the bootstrap
  token and count against the lockout warning. Since one person can enroll several admins and
  approve their own requests, starting with the setting off revokes every enrolled token and every
  token minted with one. OIDC stays the recommended sign-in; see
  [Signing in without OIDC](docs/security.md#signing-in-without-oidc).
- **Breaking, security fix:** unsetting `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN` revokes every token
  the bootstrap token minted, directly or with a token it minted (such as those its admins
  issued with the tokens it created for them), recording `token.revoked` for each; tokens minted
  through a sign-in are kept. Before, only the bootstrap admin's own tokens were revoked, so
  whoever held the bootstrap token could keep a requester's and an admin's token it issued,
  create an approver with that admin and approve their own request. Admins now get credentials
  by signing in: configure OIDC, create the first admins with the bootstrap token, link their
  sign-ins, unset the token and sign in. With no OIDC, or no admin linked to it, the server
  logs a warning that nobody can sign in. The end-to-end tests and an optional Compose file
  (`docker-compose.keycloak.yml`) sign in with a trial Keycloak realm (`deploy/keycloak`), its
  image pinned by digest; see [Upgrading](docs/upgrading.md#approvals).
- OIDC sign-in documents Auth0, PingOne, Keycloak and Amazon Cognito next to Okta, Entra ID and
  Google. Cognito has no device sign-in, so `weirkey login` doesn't work with it.
- **Breaking, security fix:** approvals need `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN` unset first. While
  the bootstrap admin holds a live token, Weirkey traces control through the admins it created
  like any other admin's, so a request can't be approved, run or collected when the bootstrap
  admin set up, directly or through those admins, both the request's credential and the
  approver's. Before, one admin between the bootstrap admin and the approver hid it, so whoever
  held the bootstrap token could set up a requester and an approver and approve their own
  request. Create the first admins, then unset the variable and restart; see
  [Upgrading](docs/upgrading.md#approvals) and the [quickstart](docs/quickstart.md).
- **Config Connector (breaking):** a request may name only the service accounts listed in the
  system's `config.allow_service_accounts`, even ones in the system's own project, and only by
  email: a `serviceAccountRef` (or reference of kind `IAMServiceAccount`) by `name` or numeric
  account ID, or a service account field, `serviceAccount:` member or `serviceAccounts/` path
  holding anything but a listed email, is refused. Kinds that run
  code as a service account, such as Compute Engine VMs and instance templates, Cloud Run,
  Cloud Functions, Cloud Scheduler, Workflows, Cloud Build triggers and Dataproc, now need
  `config.allow_job_kinds` like BigQuery and Dataflow jobs. Existing systems need a replacement
  registered under a new name with these settings; see
  [Upgrading](docs/upgrading.md#cloud-resources) and [Cloud resources](docs/guides/cloud-controllers.md).
- The web UI and the Backstage plugin quote string parameters in the scope line and show
  control, format and line-separator characters (such as U+202E) as `\u202e`-style escapes, so
  direction-changing characters can't reorder the scope an approver reads.
- **Terraform (breaking):** nothing reusable is left on disk between a plan and its apply. Once
  Weirkey accepts a plan it may apply, the run key works no more and the plan step gets a
  one-time apply ticket, bound to the run and the SHA-256 digest of the plan file, which is all it
  leaves beside the plan. The apply step trades it, with the plan file's digest, for the apply
  (`POST /v1/terraform/runs/{id}/apply` now takes `apply_ticket` and `plan_digest`, not
  `run_key`); Atlantis's apply phase, which plans again, claims the run with it. On Atlantis it
  works only once Weirkey has asked Atlantis to apply. An early ticket or a different plan file
  fails the run; a wrong or used one is refused. Plans without `plan_digest` are refused, so
  upgrade the `weirkey` on your runners with the server.
- **Atlantis (breaking):** Weirkey's step running for a pull request or a fork with the Atlantis
  runner token is refused with 403, fails the repository's open Atlantis runs, logs a warning and
  records `terraform.shared_runner`: that Atlantis server runs untrusted code where Weirkey's runs
  are applied. The Terraform guide and security model now require a separate Atlantis server and
  OS user per trust level.
- Collecting credentials or running a change no longer refuses the requester's token just
  because its issuer once issued an approver a different token. Each approval now records who
  issued the token or linked the sign-in it was made with (database migration), and only those
  people are checked. Approvals recorded before this upgrade are still checked against
  everyone who could ever act as the approver.
- **Breaking:** the server refuses to start without `WEIRKEY_EVIDENCE_KEY`. Set
  `WEIRKEY_ALLOW_UNKEYED_EVIDENCE=true` to run without it for a local trial. It also refuses
  to start without the key once the evidence log has been signed with one, and with a key when
  the existing log was written without one: keep such a log with the opt-out, or start keyed
  evidence on a new database.
- The Python and TypeScript clients, and so the CLI and every integration, send the API token
  only to an `https://` URL or to `http://` on localhost, `127.0.0.1` or `::1`. A plain
  `http://` URL to another host now fails before any request. So does the `weirkey terraform`
  step, which sends the runner token: it stops before it reads the token.
- Collecting credentials (`POST /v1/requests/{id}/credentials`) or running a change
  (`/execute`) returns 403 when the caller's token or sign-in was issued or linked by an approver
  of the request or by anyone who controls an approver's credentials, directly or through an
  admin they set up. `credential.issued`, `action.executed` and cancel revocation events record
  `token_id` and `token_issued_by_id`.
- **Terraform (breaking):** the key Weirkey starts a CI pipeline with now only claims the run,
  once. The claim returns the run's own key, and every later call needs it. Upgrade the `weirkey`
  pinned in your pipelines' `weirkey-requirements.txt` with the server: older steps send the
  first key with their plan, which is refused. Azure DevOps pipelines need a `weirkey_run_key`
  pipeline variable that is secret and settable at queue time; see the
  [Terraform guide](docs/guides/terraform.md).
- `weirkey gate` (and the GitHub Action and pipeline steps built on it) now needs `--system`,
  `--action` and `--resource` unless `--execute` is set, and fails if the approved scope differs
  from the one asked for. Before, a gate without `--action` passed on an approval for whatever
  scope Weirkey proposed from the text, which could be a different change than the pipeline
  makes. To upgrade, add the scope to free-text gates, or add `--execute`.
- **Airflow (breaking):** `WeirkeyRequestOperator` now needs `system`, `action` and
  `scope_resources` unless `execute_change=True`, and cancels the request and fails if the
  approved scope differs from the one asked for, as `weirkey gate` does. Before, an operator
  with only `text` succeeded on an approval for whatever scope Weirkey proposed from the text.
  To upgrade, add the scope to operators that only give `text`, or set `execute_change=True`.
- Each release publishes `weirkey-server-requirements.txt`, which pins `weirkey-server` and every
  dependency to the tested version with hashes. The install docs download it from a fixed
  release, check it with `gh attestation verify --source-ref refs/tags/vX.Y.Z`, then run
  `pip install --require-hashes -r weirkey-server-requirements.txt`, and recommend the container
  image or Helm chart for production. See [Install](docs/deploy/install.md).
- **Breaking:** `docker-compose.yml` needs `WEIRKEY_POSTGRES_PASSWORD` instead of using a fixed
  Postgres password, keeps Postgres on an internal network, and runs OPA on `127.0.0.1` inside the
  API container's network namespace, so other containers and the host can't reach OPA's
  unauthenticated policy API. See [Install](docs/deploy/install.md) to set the password on an
  existing volume.
- The Helm chart and `docker-compose.yml` pull images by digest, and only the API container
  gets the pod's ServiceAccount token, not the OPA sidecar. A custom `image.tag` or `opa.image.tag`
  is still pulled by tag unless `image.digest` or `opa.image.digest` is set.
- `WEIRKEY_CONNECTORS` (Helm: `connectors:`) loads only the connectors an installation lists.
  If it is unset, every connector loads as before and the server logs a warning.
  `weirkey-server connectors` and `GET /v1/connectors` (admins only) show what is loaded. See
  [Choose connectors](docs/deploy/connectors.md).
- Scope resources may no longer contain control, format or line-break characters (`\n`, `\r`,
  U+2028, bidi overrides and the like); such requests get a 422. The Slack approval card also
  shows any such character as an escape, so a resource can't add fake lines to the card.
- **Config Connector** refuses bare project IDs for another project: fields named `projectId`,
  `project` or `projectNumber` at any depth, and BigQuery table names in `table` fields and in
  BigQuery kinds' `query` fields. Kinds that run SQL or a job from the spec, such as
  `bigqueryjobs.bigquery.cnrm.cloud.google.com`, need `config.allow_job_kinds`. See
  [Cloud resources](docs/guides/cloud-controllers.md).
- **Security fix:** the starter policy (`starter-2`) counts only listed actions as reads
  (`kubernetes.pods.logs`, `terraform.plan`) on systems of their connector's kind, instead of
  any action whose last word is a read word such as `.read` or `.get`. Every action on a system
  of a kind no built-in connector serves now needs approval unless the policy lists it. See
  [Policy](docs/guides/policy.md).
- Web UI: an open request's details now update when you refresh, act on it, or cancel it.
- **Breaking:** Backstage sign-in goes through a new backend plugin,
  `backstage-plugin-weirkey-backend`, which checks the user's Backstage sign-in and calls Weirkey
  with an assertion it signs for that user and that one call. Weirkey no longer accepts
  Backstage user tokens: Backstage sends the same token to other proxy targets and backend
  plugins, and any of them could replay it to approve as the user. Replace
  `WEIRKEY_BACKSTAGE_AUTH_URL` with `WEIRKEY_BACKSTAGE_PUBLIC_KEY`, set `weirkey.baseUrl` and
  `weirkey.privateKey` in Backstage, and remove the `/weirkey` proxy endpoint; the server
  refuses to start with `WEIRKEY_BACKSTAGE_AUTH_URL` set. See the
  [Backstage plugin](backstage-plugin/README.md).
- **Breaking, security fix:** a Backstage sign-in can only view and ask. Weirkey returns 403
  when it approves, denies, re-scopes, runs, cancels or collects a request, and the backend
  plugin no longer passes those calls on. The plugin signs an assertion for anyone who holds a
  user's Backstage token, and Backstage forwards that token to every proxy endpoint with
  `credentials: forward` and to other backend plugins, so any of them could approve as the user.
  The Backstage page lists requests waiting for you and points to the
  [web UI](docs/guides/web-ui.md), Slack or the CLI to decide, run or cancel them; `decide`,
  `cancel` and `execute` are gone from the frontend plugin's `WeirkeyApi`.
- Unsetting `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN` revokes every token the bootstrap admin holds and
  unlinks any sign-in it has. The bootstrap admin can no longer approve requests, rotate its
  token, get tokens minted for it or have a sign-in linked; approve as an admin it created, and
  change the variable to rotate its token.
- **Security fix:** requests made by the bootstrap admin, or by its agents, can't be approved:
  make requests as an admin it created. A token an admin mints for itself
  (`POST /v1/actors/{id}/tokens` on itself) or a sign-in it links for itself
  (`PATCH /v1/actors/{id}`) now counts as issued or linked by whoever set up the credential it
  used, as rotating does, and is refused if Weirkey doesn't know who that was. Tokens admins
  minted for themselves before count as set up by everyone who could act as that admin.
- `weirkey terraform plan` and `apply` keep the run key off disk while Terraform runs, for
  Atlantis and for CI jobs that plan and apply in separate steps, so Terraform code can't use it
  to report a run's outcome. If Atlantis reports a failed apply for a run marked applied, the
  request fails instead of reporting the change as made.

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
