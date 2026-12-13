# Configuration

| Variable                          | Default                  |
|-----------------------------------|--------------------------|
| `WEIRKEY_DATABASE_URL`            | `sqlite:///./weirkey.db` |
| `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`   | unset (no admin created; unsetting it later revokes it) |
| `WEIRKEY_EVIDENCE_KEY`            | unset (unkeyed SHA-256; set it in production) |
| `WEIRKEY_BOOTSTRAP_ADMIN_NAME`    | `admin`                  |
| `WEIRKEY_MAX_REQUEST_TTL_SECONDS` | `28800`                  |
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
| `WEIRKEY_BACKSTAGE_AUTH_URL`      | unset (Backstage sign-in off) |
| `WEIRKEY_OIDC_ISSUER`             | unset (OIDC sign-in off) |
| `WEIRKEY_OIDC_CLIENT_ID`          | unset (OIDC sign-in off) |
| `WEIRKEY_OIDC_USER_CLAIM`         | `sub`                    |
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
| `WEIRKEY_ARGOCD_URL`              | unset (GitOps changes off) |
| `WEIRKEY_ARGOCD_TOKEN`            | unset (GitOps changes off) |
| `WEIRKEY_SWEEP_INTERVAL_SECONDS`  | `30` (`0` turns it off)  |

`WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`, `WEIRKEY_EVIDENCE_KEY`, `WEIRKEY_RUNNER_TOKEN` and
`WEIRKEY_ATLANTIS_RUNNER_TOKEN` must be at least 32 characters. Keep `WEIRKEY_EVIDENCE_KEY` stable: changing it
makes existing events fail verification.

**Identities.** Give each person one human actor; to link Slack or Backstage later, set
`external_id` on that actor instead of creating another. Whoever minted a token, or last set an actor's
`external_id`, can act as that actor, even after rotation. So a request can't be approved by
the admin who issued the token or linked the login it was submitted or scoped with, nor with
a token or sign-in that the requester (or the agent's owner) issued or linked. An admin's
own request needs an approver whose token or link another admin set up. Links made before
Weirkey recorded who set them, and requests submitted before then, count as set up by any
admin: an admin's request can't be approved through such a link, and such a request needs a
non-admin approver. To clear that, an admin the request doesn't involve re-sends the actor's
current `external_id` (`PATCH /v1/actors/{id}`).

**Capacity.** `weirkey execute` on a `terraform` system holds one of the replica's 40 request
threads while it waits for the run, so a replica serves about 40 runs at once; further calls
wait for a free thread. Add replicas to serve more. A run outlives a restart of the replica
that started it: the runner keeps it, and Weirkey records `"status": "applying"` with its URL.
