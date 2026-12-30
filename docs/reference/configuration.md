# Configuration

| Variable                          | Default                  |
|-----------------------------------|--------------------------|
| `WEIRKEY_DATABASE_URL`            | `sqlite:///./weirkey.db` |
| `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`   | unset (no admin created; unsetting it later retires the bootstrap admin) |
| `WEIRKEY_EVIDENCE_KEY`            | required (the server won't start without it) |
| `WEIRKEY_ALLOW_UNKEYED_EVIDENCE`  | `false` (`true` starts without the key, using unkeyed SHA-256; local trials only) |
| `WEIRKEY_BOOTSTRAP_ADMIN_NAME`    | `admin`                  |
| `WEIRKEY_MAX_REQUEST_TTL_SECONDS` | `28800`                  |
| `WEIRKEY_DEFAULT_TOKEN_TTL_DAYS`  | `90`                     |
| `WEIRKEY_MAX_TOKEN_TTL_DAYS`      | `365`                    |
| `WEIRKEY_OPA_URL`                 | unset (approval for all) |
| `WEIRKEY_OPA_DECISION_PATH`       | `weirkey/decision`       |
| `WEIRKEY_OPA_TIMEOUT_SECONDS`     | `5.0`                    |
| `WEIRKEY_LLM_URL`                 | unset (built-in rules)   |
| `WEIRKEY_LLM_MODEL`               | `gpt-4o-mini`            |
| `WEIRKEY_LLM_API_KEY`             | unset                    |
| `WEIRKEY_LLM_TIMEOUT_SECONDS`     | `20.0`                   |
| `WEIRKEY_SLACK_SIGNING_SECRET`    | unset (Slack routes off) |
| `WEIRKEY_SLACK_BOT_TOKEN`         | unset (no cards posted)  |
| `WEIRKEY_SLACK_APPROVAL_CHANNEL`  | unset (no cards posted)  |
| `WEIRKEY_SLACK_API_URL`           | `https://slack.com/api`  |
| `WEIRKEY_BACKSTAGE_PUBLIC_KEY`    | unset (Backstage sign-in off; the backend plugin's Ed25519 public key, PEM) |
| `WEIRKEY_OIDC_ISSUER`             | unset (OIDC sign-in off) |
| `WEIRKEY_OIDC_CLIENT_ID`          | unset (OIDC sign-in off) |
| `WEIRKEY_OIDC_USER_CLAIM`         | `sub`                    |
| `WEIRKEY_WORKLOAD_OIDC_ISSUERS`   | unset (workload OIDC for agents off; JSON array of `{"name", "issuer", "audience", "jwks_uri"?}`) |
| `WEIRKEY_ALLOW_ENROLLED_TOKENS`   | `false` (`true` lets admins sign in with tokens they made and enrolled by hash, until OIDC is ready; read the [risks](../security.md#signing-in-without-oidc) first) |
| `WEIRKEY_UI_ENABLED`              | `true` (web UI at `/ui/`) |
| `WEIRKEY_CONNECTORS`              | unset (every built-in connector; see [Choose connectors](../deploy/connectors.md)) |
| `WEIRKEY_KUBECONFIG`              | unset (`~/.kube/config`) |
| `WEIRKEY_KUBERNETES_ACCESS_NAMESPACE` | unset (target namespace) |
| `WEIRKEY_HCP_TERRAFORM_TOKEN`     | unset (HCP Terraform runs refused) |
| `WEIRKEY_HCP_TERRAFORM_ADDRESS`   | `https://app.terraform.io` |
| `WEIRKEY_SPACELIFT_ENDPOINT`      | unset (Spacelift runs refused) |
| `WEIRKEY_SPACELIFT_API_KEY_ID`    | unset                    |
| `WEIRKEY_SPACELIFT_API_KEY_SECRET`| unset                    |
| `WEIRKEY_ATLANTIS_URL`            | unset (Atlantis runs refused) |
| `WEIRKEY_ATLANTIS_TOKEN`          | unset                    |
| `WEIRKEY_GITHUB_ACTIONS_TOKEN`    | unset (GitHub Actions runs refused) |
| `WEIRKEY_GITHUB_API_URL`          | `https://api.github.com` |
| `WEIRKEY_GITLAB_TOKEN`            | unset (GitLab CI runs refused) |
| `WEIRKEY_GITLAB_URL`              | `https://gitlab.com`     |
| `WEIRKEY_AZURE_DEVOPS_TOKEN`      | unset (Azure DevOps runs refused) |
| `WEIRKEY_AZURE_DEVOPS_URL`        | `https://dev.azure.com`  |
| `WEIRKEY_JENKINS_URL`             | unset (Jenkins runs refused) |
| `WEIRKEY_JENKINS_USER`            | unset                    |
| `WEIRKEY_JENKINS_TOKEN`           | unset                    |
| `WEIRKEY_BITBUCKET_TOKEN`         | unset (Bitbucket Pipelines runs refused) |
| `WEIRKEY_BITBUCKET_USER`          | unset (access token)     |
| `WEIRKEY_BITBUCKET_API_URL`       | `https://api.bitbucket.org/2.0` |
| `WEIRKEY_CIRCLECI_TOKEN`          | unset (CircleCI runs refused) |
| `WEIRKEY_CIRCLECI_URL`            | `https://circleci.com`   |
| `WEIRKEY_BUILDKITE_TOKEN`         | unset (Buildkite runs refused) |
| `WEIRKEY_BUILDKITE_API_URL`       | `https://api.buildkite.com` |
| `WEIRKEY_TEAMCITY_URL`            | unset (TeamCity runs refused) |
| `WEIRKEY_TEAMCITY_TOKEN`          | unset (TeamCity runs refused) |
| `WEIRKEY_TEKTON_DASHBOARD_URL`    | unset (Tekton runs have no URL) |
| `WEIRKEY_ARGO_URL`                | unset (Argo runs have no URL) |
| `WEIRKEY_HARNESS_TOKEN`           | unset (Harness runs refused) |
| `WEIRKEY_HARNESS_URL`             | `https://app.harness.io` |
| `WEIRKEY_RUNNER_TOKEN`            | unset (pipeline step callbacks off) |
| `WEIRKEY_ATLANTIS_RUNNER_TOKEN`   | unset (Atlantis step callbacks off) |
| `WEIRKEY_GITOPS_TOKEN`            | unset (GitOps changes off) |
| `WEIRKEY_GITOPS_USERNAME`         | `x-access-token`         |
| `WEIRKEY_GITOPS_AUTHOR_NAME`      | `Weirkey`                |
| `WEIRKEY_GITOPS_AUTHOR_EMAIL`     | `weirkey@weirkey.invalid` |
| `WEIRKEY_ARGOCD_URL`              | unset (Argo CD connector and GitOps cloud changes off) |
| `WEIRKEY_ARGOCD_TOKEN`            | unset (Argo CD connector and GitOps cloud changes off) |
| `WEIRKEY_SWEEP_INTERVAL_SECONDS`  | `30` (`0` turns it off)  |

`WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`, `WEIRKEY_EVIDENCE_KEY`, `WEIRKEY_RUNNER_TOKEN` and
`WEIRKEY_ATLANTIS_RUNNER_TOKEN` must be at least 32 characters. Keep `WEIRKEY_EVIDENCE_KEY` stable: changing it
makes existing events fail verification. The server also refuses to start without the key once
the evidence log has been signed with one, even with `WEIRKEY_ALLOW_UNKEYED_EVIDENCE=true`, and
refuses a key when the existing log was written without one: keep such a log with the opt-out,
or start keyed evidence on a new database.

**Identities.** Give each person one human actor; to link Slack or Backstage later, set
`external_id` on that actor instead of creating another. Whoever created an actor, minted
any of its tokens, or ever set its `external_id` can act as that actor, or could have, so they
keep counting after rotation, relinking or unlinking (Weirkey keeps an append-only history).
Control follows that chain: whoever can act as an admin can use whatever that admin issued or
linked. So a request can't be approved by anyone who could have made it (the requester, the
agent's owner, or anyone in the chain behind the token or login it was submitted or scoped
with), nor with a token or sign-in whose chain reaches any of them. For example, if admin A
creates admin B and B issues Sam's token, A can't approve Sam's requests, and neither can
anyone whose token B, A, or an admin B created issued. An admin's own request needs an
approver whose token or link an admin outside its chain set up. A token an admin mints for
itself, or a sign-in it links for itself, counts as set up by whoever set up the credential it
used, as a rotated token does. The bootstrap admin is the root of trust: tokens and links it
set up directly count, but once `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN` is unset, control isn't traced
through the admins it created. While the variable is set, it is traced like any other admin's,
so nothing the bootstrap admin set up, directly or through those admins, on both the request's
and the approver's side can be approved, run or collected: approvals need it unset first. It can't
approve requests, its requests (and its agents') can't be approved, and it can't rotate its
token, mint itself tokens, have a sign-in linked, have its tokens revoked or be disabled: its
only credential is `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN` (change the variable to rotate it, unset it
to retire it). It counts while any token it minted, directly or with a token it minted,
through no sign-in, still works, and such tokens can't link sign-ins: link the first admins'
sign-ins with the bootstrap token itself, so it stays their visible linker. Since it can act as anyone
it set up, use the bootstrap token only to create the first admins, then unset
`WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`: on the next start Weirkey revokes every token the bootstrap
token minted, directly or with a token it minted, and unlinks any sign-in the bootstrap admin
has. Tokens minted through a sign-in are kept, so link the first admins to their
[OIDC](../guides/oidc.md) sign-ins before unsetting it; with no OIDC or no linked admin, the
server warns that nobody can sign in. Links made before Weirkey recorded who set them,
and requests submitted before then, count as set up by any admin; upgrading recovers who set
earlier links from the evidence log where it can. Since an
admin set up every token, nothing can be approved through such a link until an admin the
request doesn't involve re-sends the actor's current `external_id` (`PATCH /v1/actors/{id}`),
and such a request can't be approved at all: submit it again. Re-sending fixes the actor's own
sign-in, but the unknown linker stays in its history, so tokens it issued and links it set
still count as set up by any admin: have another admin reissue them.

**API tokens.** New tokens expire after `WEIRKEY_DEFAULT_TOKEN_TTL_DAYS`; pass
`expires_in_days` (up to `WEIRKEY_MAX_TOKEN_TTL_DAYS`) when creating an actor, issuing a token
or rotating, and renew with `weirkey token rotate`. The bootstrap token, and tokens made
before upgrading, don't expire. `GET /v1/actors/{id}/tokens` (admin) and
`GET /v1/actors/me/tokens` show when each token expires and was last used (to within 5
minutes), never the token itself. A token minted while signed in through Backstage or OIDC,
or with a token that was, records that sign-in: relinking or unlinking it revokes those
tokens, including ones minted for other actors, since whoever held the sign-in saw them.
Tokens minted with other API tokens keep working; disabling an actor still revokes its and
its agents' tokens.

**Workload OIDC for agents.** Set `WEIRKEY_WORKLOAD_OIDC_ISSUERS` to a JSON array of trusted
`https://` OIDC issuers (for example GitHub Actions, Kubernetes ServiceAccount OIDC, SPIFFE, or
cloud/vendor workload issuers) so `agent` actors can authenticate with short-lived signed JWTs
instead of static API tokens. Each entry sets `name` (`[a-z0-9][a-z0-9._-]{0,63}`), `issuer`,
`audience`, and optional `jwks_uri` (if omitted, keys are discovered from
`/.well-known/openid-configuration`). Link an agent by setting its `external_id` to
`workload:<name>:<sub>`. Asymmetric JWT algorithms only (`RS*`, `ES*`, `PS*`, `EdDSA`); disabling
the agent or its human owner immediately rejects its workload JWTs, and the admin who linked the
workload identity stays subject to Segregation of Duties.

**Capacity.** `weirkey execute` on a `terraform` system holds one of the replica's 40 request
threads while it waits for the run, so a replica serves about 40 runs at once; further calls
wait for a free thread. Add replicas to serve more. A run outlives a restart of the replica
that started it: the runner keeps it, and Weirkey records `"status": "applying"` with its URL.
