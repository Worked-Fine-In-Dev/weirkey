# Upgrading

Each minor version before 1.0 can include breaking changes. Read the section for every version
you're upgrading past, oldest first, before upgrading a deployment; the
[changelog](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/CHANGELOG.md) lists every
change.

## Before you upgrade

- **Back up the database.** `weirkey-server` applies its migrations when it starts (or run
  `alembic upgrade head`), and they can't be undone without a backup.
- **Keep `WEIRKEY_EVIDENCE_KEY` unchanged,** and set it while migrating: the upgrade signs the
  head of the evidence chain with it, so `weirkey verify` also catches removed recent events. A
  `--sql` (offline) migration can't do this; run it online.

## Upgrading to 0.5

0.5 requires no database schema migration from 0.4, and existing human-owned agents, static tokens,
and cloud-controller systems keep working. Review these behavioral changes before upgrading:

- **Scaling to zero requires approval by default:** the starter OPA policy now sets
  `min_auto_replicas := 1` and requires integer `replicas`, so `kubernetes.scale` with
  `replicas: 0` requires human approval unless you override `min_auto_replicas` in your policy.
- **Startup evidence key verification:** `weirkey-server` now refuses to start if
  `WEIRKEY_EVIDENCE_KEY` does not match the existing evidence chain in the database. Keep the same
  key across upgrades.
- **Agent ownership transfer revokes static tokens:** changing or clearing a human-owned agent's
  `owner_id` via `PATCH /v1/actors/{id}` (or `weirkey actors update --owner` / `--clear-owner`)
  now revokes the agent's existing static API tokens so a former owner cannot keep using them.
  Workload OIDC agents are unaffected.
- **Fail-fast `config.managed_labels` validation:** `POST /v1/systems` for `ack`, `aso`, `kcc`,
  and `crossplane` now returns `422` immediately if `config.managed_labels` is empty or contains
  invalid Kubernetes label keys or values.
- **Scope parameter names:** request scope parameter names must be identifier-like (`^[A-Za-z_][A-Za-z0-9_.-]{0,63}$`).

## Upgrading to 0.4

0.4 closes more ways for whoever holds the bootstrap token to approve their own requests, requires
an evidence key, and moves Backstage sign-in to a backend plugin. Upgrade the `weirkey` package in
your pipelines and on your runners with the server.

### Approvals

- **Approvals need the bootstrap token unset first.** While `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN` is
  set, the bootstrap admin counts as having set up everything it set up through the admins it
  created, so a request can't be approved, run or collected when it set up, directly or through
  them, both the request's credential and the approver's. Since it creates the first admins,
  that is almost every request. Unset it and restart once the first admins exist.
- **Unsetting the bootstrap token revokes every token it minted,** directly or with a
  token it minted, such as those its admins issued with the tokens it created for them; tokens
  minted through a sign-in are kept. Before, only the bootstrap admin's own tokens were revoked,
  so whoever held the bootstrap token kept working credentials for everything it set up. If the
  token is already unset, the next start revokes them. Admins then get credentials only by
  signing in, so first configure [OIDC](guides/oidc.md), create the admins with the bootstrap
  token, link their sign-ins (`--external-id oidc:<sub>`), then unset it and sign in. With no
  OIDC or no linked admin, the server warns that nobody can sign in; set the token again (a new
  value) to recover. Have the admins reissue tokens set up through bootstrap-issued ones.
- **Tokens the bootstrap token minted can't link sign-ins,** directly or through a
  token it minted, unless minted through a sign-in: setting `external_id` with one, even an
  admin's own, returns 422. Link sign-ins with the bootstrap token itself, or sign in first.
  Its tokens can't be revoked (`DELETE /v1/actors/{id}/tokens`) nor the bootstrap admin
  disabled through the API: change or unset `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`. Sign-ins linked
  before upgrading by an admin the bootstrap admin created, while the variable was set, may
  have been linked with such a token: check the `actor.created` and `actor.updated` events
  from that time and have an admin it doesn't involve relink or unlink any that weren't the
  admin's own sign-in. If the bootstrap admin's tokens were revoked or it was disabled through
  the API, unset the variable and restart to revoke what it minted.
- **The bootstrap admin's own requests can't be approved.** Make requests as an admin it created.
  A token an admin minted for itself, or a sign-in it linked for itself, counts as set up by
  whoever set up the credential it used; tokens minted that way before upgrading count as set
  up by everyone who could act as that admin.

### Server and clients

- **The server needs `WEIRKEY_EVIDENCE_KEY`.** It refuses to start without it, without it once
  the evidence log has been signed with one, and with it when the existing log was written
  without one. `WEIRKEY_ALLOW_UNKEYED_EVIDENCE=true` runs without a key, for a local trial or to
  keep an unkeyed log; otherwise start keyed evidence on a new database
  ([Configuration](reference/configuration.md)).
- **Docker Compose needs `WEIRKEY_POSTGRES_PASSWORD`** instead of a fixed Postgres password; set
  it on an existing volume as [Install](deploy/install.md#docker-compose) shows. OPA now listens
  only inside the API container's network.
- **Clients send the API token only to `https://`,** or to `http://` on localhost, `127.0.0.1` or
  `::1`. The CLI, the SDKs, every integration and the `weirkey terraform` step fail before any
  request on a plain `http://` URL to another host.
- **Scope resources with control, format or line-break characters** (`\n`, U+2028, bidi
  overrides and the like) get a 422.

### Backstage

- **Sign-in goes through `backstage-plugin-weirkey-backend`.** Weirkey no longer accepts
  Backstage user tokens: replace `WEIRKEY_BACKSTAGE_AUTH_URL` with
  `WEIRKEY_BACKSTAGE_PUBLIC_KEY`, set `weirkey.baseUrl` and `weirkey.privateKey` in Backstage, and
  remove the `/weirkey` proxy endpoint. The server refuses to start with
  `WEIRKEY_BACKSTAGE_AUTH_URL` set ([Backstage](guides/backstage.md)).
- **A Backstage sign-in can only view and ask.** Approving, denying, re-scoping, running,
  cancelling and collecting return 403; use the [web UI](guides/web-ui.md), Slack or the CLI.
  `decide`, `cancel` and `execute` are gone from the frontend plugin's `WeirkeyApi`.

### Policy

- **The starter policy (`starter-2`) counts only listed actions as reads**
  (`kubernetes.pods.logs`, `terraform.plan`) on systems of their connector's kind. Every action
  on a system of a kind no built-in connector serves now needs approval unless the policy lists
  it ([Policy](guides/policy.md)).

### Terraform and pipelines

- **The key a pipeline starts with only claims the run, once.** The claim returns the run's own
  key, which every later call needs, so older steps are refused. Upgrade the `weirkey` pinned in
  your pipelines' `weirkey-requirements.txt`. Azure DevOps pipelines need a `weirkey_run_key`
  pipeline variable that is secret and settable at queue time ([Terraform](guides/terraform.md)).
- **Applies need a one-time apply ticket.** Once Weirkey accepts a plan, the run key works no
  more: the plan step leaves an apply ticket, bound to the plan file's digest, for the apply step.
  A step older than 0.4 sends no digest and its plan is refused, so upgrade the `weirkey` on your
  runners and Atlantis servers with the server.
- **Atlantis servers that plan pull requests can't run Weirkey's runs.** When Weirkey's step
  runs for a pull request or a fork with the Atlantis runner token, Weirkey refuses it and fails the
  repository's open Atlantis runs. Run a separate Atlantis server and OS user for pull requests'
  plans ([Terraform](guides/terraform.md#atlantis)).
- **`weirkey gate` needs the scope.** The gate, the GitHub Action and the pipeline steps built on
  it need `--system`, `--action` and `--resource` unless `--execute` is set, and fail if the
  approved scope differs from the one asked for. Add the scope to free-text gates, or add
  `--execute` ([GitHub Action](guides/github-action.md)).
- **Airflow's `WeirkeyRequestOperator` needs the scope too:** `system`, `action` and
  `scope_resources` unless `execute_change=True` ([Pipelines](guides/pipelines.md)).

### Cloud resources

- **Existing Config Connector systems refuse more requests.** Applies that name a service account
  anywhere in the spec, even one in the system's own project, or that use a newly gated kind
  (Compute Engine VMs and instance templates, Cloud Run, Cloud Functions, Cloud Scheduler,
  Workflows, Cloud Build triggers, Dataproc) are refused until the system's config sets
  `allow_service_accounts` or `allow_job_kinds`. A system's config can't be edited, so that
  requests already approved keep the config they were approved under. To restore them, register
  a new system under a new name with `allow_service_accounts` and `allow_job_kinds` set. List
  only accounts whose rights stay inside the project, never Config Connector's own. Name them by
  email: `{"serviceAccountRef": {"external": "<email>"}}`, not by `name` or account ID. Then point
  agents and pipelines at the new name and stop using the old one
  ([Cloud resources](guides/cloud-controllers.md)).
- **Config Connector refuses bare project IDs for another project** in fields named
  `projectId`, `project` or `projectNumber` at any depth, and BigQuery table names in `table`
  fields and BigQuery kinds' `query` fields. Kinds that run SQL or a job from the spec, such as
  `bigqueryjobs.bigquery.cnrm.cloud.google.com`, need `config.allow_job_kinds`.

## Upgrading to 0.2

0.2 closes several ways to get around approvals, so some setups that worked on 0.1 now need a
change.

### Approvals

- **Whoever set up a credential can't approve requests made with it.** An admin can't approve a
  request made with a token they issued or a sign-in they linked, or through an admin they
  created. So the bootstrap admin can't set up both a requester and that requester's approver:
  use the bootstrap token only to create the first admins, have a second admin set up
  approvers, then unset `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`
  ([Configuration](reference/configuration.md)).
- **Sign-ins linked before 0.2** count as linked by any admin, where the evidence log doesn't
  show who linked them. Nothing can be approved through such a link until an admin the request
  doesn't involve re-sends the actor's `external_id` (`PATCH /v1/actors/{id}`). Requests
  submitted through it before the upgrade can't be approved at all: submit them again. Tokens
  issued and links set through such a sign-in still count as set up by any admin, so have
  another admin reissue them.
- **The starter policy** requires a human approval for Terraform runs in production.

### Tokens and sign-in

- **New API tokens expire after 90 days** (`WEIRKEY_DEFAULT_TOKEN_TTL_DAYS`, at most
  `WEIRKEY_MAX_TOKEN_TTL_DAYS`, 365). Tokens from before the upgrade and the bootstrap token
  don't expire. Renew with `weirkey token rotate`; `weirkey token list` and
  `weirkey actors tokens <id>` show expiry and last use.
- **Relinking or unlinking a sign-in revokes the tokens minted through it,** including tokens it
  issued for agents. Tokens issued with an ordinary API token are kept.
- **Disabling a person revokes their agents' tokens.** Re-enabling them doesn't bring the tokens
  back; issue new ones.

### Helm chart

- **Restarts need an allowlist.** Set `rbac.restartableDeployments` to the deployments Weirkey may
  restart, or `rbac.allowAllDeploymentRestarts=true`. Without either, restarts fail with 403.
- **Request ServiceAccounts move** to `<release namespace>-access`. Let open log grants expire
  or cancel them first, then delete any `weirkey-<request id>` ServiceAccount left behind
  ([Install](deploy/install.md#helm)).

### Terraform executor

- **Every run has its own key.** Claiming a run, reporting its plan, starting its apply and
  reporting its outcome all need it, so update Weirkey's steps in your pipelines to 0.2 (the
  `actions/terraform` step, the `weirkey` package and the example pipeline templates) together
  with the server.
- **Atlantis has its own runner token.** Set `WEIRKEY_ATLANTIS_RUNNER_TOKEN` on the server and
  give the same value to the Weirkey step on Atlantis as `WEIRKEY_RUNNER_TOKEN`.
- **Runners must not run as root.** Run Weirkey's Terraform jobs only on customer-owned,
  ephemeral runners with no passwordless `sudo`, no `docker` group and no privileged container.
  GitHub-hosted runners don't qualify ([Terraform](guides/terraform.md)).
- **Flux plans are capped** at 16 MiB after decompression; larger plans are refused.

### Cloud resources

- **Config Connector** refuses other projects' service accounts anywhere in a spec, and bare
  names (`{"external": "default"}`) in references. Use the in-project form, or list a field
  whose bare name resolves in the resource's own project in the system's
  `config.allow_bare_refs` ([Cloud resources](guides/cloud-controllers.md)).
- **Azure Service Operator** checks ARM IDs anywhere in a spec's strings, including URL-encoded
  ones and ones with doubled slashes, against `config.arm_scopes`, so specs that named another
  subscription that way are now refused.
