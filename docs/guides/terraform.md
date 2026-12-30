# Terraform executor

Weirkey doesn't run Terraform. Approved requests on a `terraform` system are handed to the
runner you already use, which keeps the state, the locks and the cloud credentials. Weirkey
holds only a runner token, and no credential goes to the requester, so `weirkey credentials`
is refused; use `weirkey execute`:

```bash
weirkey ask "terraform apply aws_s3_bucket.logs in staging-infra"   # then a human approves
weirkey execute $REQ
```

| Action              | Weirkey has the runner                                              |
|---------------------|---------------------------------------------------------------------|
| `terraform.plan`    | plan the resources and records the changes; never applies           |
| `terraform.apply`   | apply creates and updates; a plan with any delete or replace is discarded |
| `terraform.destroy` | destroy only those resources                                        |

Resources are Terraform resource addresses such as `aws_instance.web`,
`aws_instance.web["a"]` or `module.app.aws_s3_bucket.logs`; a module address covers the
resources inside it. Data sources and wildcards are refused.

Weirkey starts a run that targets the approved addresses and waits for its plan. Targeting also
plans the dependencies of a target, so Weirkey checks every planned change: it must be to an
approved address and of a kind the action allows. Only then does Weirkey confirm the apply;
otherwise it discards the run, and the error lists what was wrong. The plan must be ready
within the request's window, or Weirkey cancels the run. Once confirmed, the apply belongs to
the runner: Weirkey never cancels it, and records its outcome if it finishes within the window
(plus 5 minutes), or `"status": "applying"` and the run's URL otherwise. The evidence log
records `action.executed` with the run, its URL and the planned changes.

Each system's `config` picks the runner and the workspace. A request may pick another
workspace with `params.workspace` only if it is listed in `workspaces`. Policy judges a request
by its system, so give production workspaces their own production system. The starter policy
lets `terraform.plan` through on non-production systems and sends apply and destroy for
approval.

## HCP Terraform and Terraform Enterprise

```json
{"runner": "hcp-terraform", "organization": "acme", "workspace": "staging", "workspaces": ["staging", "qa"]}
```

Set `WEIRKEY_HCP_TERRAFORM_TOKEN` to a team token that can queue and apply runs in those
workspaces and has admin access to them, which reading the JSON plan needs. For Terraform
Enterprise, also set `WEIRKEY_HCP_TERRAFORM_ADDRESS` to its URL. The workspace's own settings
still apply: Weirkey creates runs with auto-apply off, and a run held by a failed policy check
is discarded rather than overridden.

## Spacelift

```json
{"runner": "spacelift", "workspace": "payments-staging", "workspaces": ["payments-staging", "payments-qa"]}
```

`workspace` is a stack ID. Set `WEIRKEY_SPACELIFT_ENDPOINT` (for example
`https://acme.app.spacelift.io`), `WEIRKEY_SPACELIFT_API_KEY_ID` and
`WEIRKEY_SPACELIFT_API_KEY_SECRET` to a secret-based API key with write access to those stacks.

Spacelift can't start a targeted run, so Weirkey starts a tracked run, waits for its plan, then
replans it with only the approved addresses. Targeted replans need Spacelift's Business plan
or above. Stacks must have autodeploy off, or Spacelift would apply the full plan before
Weirkey checks it; Weirkey refuses autodeploy stacks. `terraform.plan` starts a proposed run
instead, which can't be applied and never triggers dependent stacks. It plans the whole stack,
so Weirkey records only the approved addresses' changes and a count of the others. Spacelift has no targeted destroy either: on Spacelift,
`terraform.destroy` applies the deletion of resources already removed from the stack's code,
and fails if the targeted plan does anything else. A run that an approval policy keeps from
being confirmed is discarded.

## Atlantis

```json
{"runner": "atlantis", "repository": "acme/infra", "ref": "main", "vcs": "Github", "workspace": "payments"}
```

`workspace` is an Atlantis project name and `vcs` is Atlantis's name for the host (`Github`,
`Gitlab`, `BitbucketCloud`, `BitbucketServer`, `AzureDevops` or `Gitea`). Set
`WEIRKEY_ATLANTIS_URL`, `WEIRKEY_ATLANTIS_TOKEN` (Atlantis's `--api-secret`) and
`WEIRKEY_ATLANTIS_RUNNER_TOKEN` (a random string of 32 or more characters, different from
`WEIRKEY_RUNNER_TOKEN`, so a CI pipeline's token can't claim an Atlantis run).

Atlantis's API can't target resources or show a plan before applying, so the project runs
Weirkey's step instead of Terraform's. Install `weirkey` on the Atlantis server, give it
`WEIRKEY_API_URL` and the Atlantis runner token as `WEIRKEY_RUNNER_TOKEN`, and set the workflow in the server-side repo
config, without letting repos override it:

```yaml
repos:
  - id: github.com/acme/infra
    workflow: weirkey
workflows:
  weirkey:
    plan:
      steps: [init, {run: weirkey terraform plan}]
    apply:
      steps: [{run: weirkey terraform apply}]
```

`weirkey terraform plan` plans only the approved addresses and sends the planned actions (not
their values) to Weirkey, which checks them. `weirkey terraform apply` applies that saved plan
only if Weirkey accepted it, the window is still open, and the commit hasn't changed, then
reports the outcome. Like Atlantis's own steps, the step runs in the project's Terraform
workspace, adds `env/<workspace>.tfvars` when it exists, and runs the Terraform or OpenTofu
version Atlantis set for the project (set `WEIRKEY_TERRAFORM` to override). Weirkey asks Atlantis to plan first and asks it to apply only after its
step accepted a plan, so a project on another workflow never applies. Only Atlantis's run for
Weirkey's API call can claim a Weirkey run: the step sends `PULL_NUM`, and a pull request's
plan (a positive number) or a fork's can't take it over, even from the branch in `ref`.
Only the step that started an apply can report how it ended. Plans and applies that Weirkey
didn't start fail at the Weirkey step, so change these projects through Weirkey only. One
request runs per project at a time. Atlantis marks its API experimental.

**HTTPS only.** The step sends the runner token, run keys and apply tickets only to an `https://`
`WEIRKEY_API_URL`, or to `http://` on localhost, `127.0.0.1` or `::1`. With a plain `http://` URL
to another host it fails before it reads the token or sends any request, since anyone on the
network path could read the token and rewrite the approved targets and Weirkey's verdict.

**Run keys and apply tickets.** The runner token only says which kind of runner is calling.
Each run also has its own key, and Weirkey stores only its hash: reporting its plan needs it.
Weirkey mints the key for the first Weirkey step that claims the run and gives it only in the
claim's response; the step keeps it in memory. A CI pipeline is started with a one-time claim
code (`weirkey_run_key`, `WEIRKEY_RUN_KEY` or the like; see each runner below), which most CI
systems show to anyone who can see the build: it claims the run once and works for nothing else.
Atlantis's API can't carry a code, so the first step to claim an Atlantis run gets its key.

Once Weirkey accepts a plan it may apply, the key works no more. Instead the plan step gets a
one-time apply ticket, bound to the run and to the SHA-256 digest of the saved plan file, and
leaves only that beside the plan for the apply phase (a CI job's separate `weirkey terraform
apply` step, or Atlantis's apply). The apply step removes the file, then trades the ticket and
the plan file's digest for the apply and the token its outcome is reported with; a plan file
that isn't the one Weirkey checked is refused. The step reads the plan file once and hashes those
bytes. On Linux, Terraform's `show` and `apply` read a sealed in-memory copy of them that nothing
can change, so a provider can't swap in another plan; the run fails if the copy can't be sealed.
Elsewhere Terraform reads the file, and the run fails if it changed while Terraform read it,
though by then `apply` may have applied it. Atlantis's apply plans again first: that step
uses the ticket to claim the run once more and gets a new key, and Weirkey gives the new plan a
new ticket. On Atlantis a ticket works only once Weirkey has asked Atlantis to apply. An early
ticket, or a claim with the key or claim code once the run is claimed, shows that something else
holds it: the run fails and nothing is applied. A wrong or used ticket is refused. Terraform runs as the step's user,
so the step removes the ticket file before it starts Terraform and writes it only after
Terraform exits. If Atlantis reports that the apply failed while the run says applied, Weirkey
reports the request failed instead of applied. A step that holds the runner token therefore can't
touch another pipeline's run, even knowing its ID or project. Where the CI system has secret
parameters, Weirkey sends the claim code as one (TeamCity and Azure DevOps).

**Keeping the runner token from Terraform.** Terraform's providers, modules and `external`
programs run as the step's user, which can read the environment of the step and of every
process above it (`/proc/<pid>/environ` on Linux), not just the one Terraform gets. So the step
reads the token from `WEIRKEY_RUNNER_TOKEN_FD` (a pipe it closes) or `WEIRKEY_RUNNER_TOKEN_FILE`
(a file it deletes) before Terraform starts, and on Linux marks itself undumpable, so processes
of the same user can't read its memory or environment. The `actions/terraform` step and the Argo,
Tekton, Jenkins and GitLab CI examples deliver the token that way. Where the CI system gives
secrets only as variables (`WEIRKEY_RUNNER_TOKEN`), they stay in the environment of the CI
agent's processes, which Terraform can read; there the run key still limits the token to the
step's own run, but run such pipelines only for Weirkey, on runners no untrusted code shares.
On Atlantis, the token is in the server's environment, which every project's Terraform can
read: give Atlantis its own runner token, as above, and keep it apart from untrusted code, as
below.

**One Atlantis server per trust level.** Every plan Atlantis runs, including a pull request's,
runs its Terraform code (providers, modules, `external` programs) as the Atlantis server's
user. That user can read the runner token, the server's other secrets and cloud credentials,
and what Weirkey's step leaves between plan and apply. The apply ticket keeps that from being
used before Weirkey asks Atlantis to apply, but code still running then could race the real
step, and with the cloud credentials it needs no Weirkey at all. So untrusted pull requests'
plans must never run on the Atlantis server, or as the OS user, that holds Weirkey's runner
token, the apply credentials or Weirkey's tickets. Run one Atlantis server, under its own OS user
and on its own host or pod, per trust level: one for Weirkey's runs, with the runner token and
the apply credentials and no pull request plans (no webhooks from the repository, or
`--disable-autoplan` and only Weirkey's workflow allowed), and a separate one, without them, for
pull requests' plans. Don't share the data directory, the home directory or the cloud
credentials between them. Weirkey's step checks what it can: when it runs for a pull request or
a fork with the Atlantis runner token, which happens only on a shared server, Weirkey refuses
it, fails the repository's open Atlantis runs, logs a warning and records a
`terraform.shared_runner` evidence event. It can't see pull requests' plans that don't run its
step, so keep the servers apart even then.

**Runners without root.** Run Weirkey's Terraform jobs only on runners where the job's user is
not root and can't become root: no passwordless `sudo`, no `docker` group, no privileged
container. Being undumpable only stops processes of the same user, and root can read any
process's memory, so Terraform code that can get root reads the runner token from the Weirkey
step. GitHub-hosted runners give the job passwordless `sudo`, so there root can read the runner
token: don't use them for production. Use self-hosted or other customer-owned runners set up
without root, and check other CI systems' hosted runners the same way, since many run jobs as
root. Make the runners ephemeral, too: one job per runner, which starts clean (GitHub's
`--ephemeral` or just-in-time runners). Otherwise a provider from an earlier job can leave a
process or change a file on the runner, under the same user, that the next job's Weirkey step
then runs with the runner token. The run key only limits a leaked token to its own run; it
doesn't keep the token secret.

## GitHub Actions

```json
{"runner": "github-actions", "repository": "acme/infra", "ref": "main", "workspace": "live/payments"}
```

`workspace` is the directory of the Terraform configuration in the repository. Set
`WEIRKEY_GITHUB_ACTIONS_TOKEN` to a token that can dispatch and cancel workflow runs in that
repository (a fine-grained token or GitHub App with Actions write access), and
`WEIRKEY_RUNNER_TOKEN`. `WEIRKEY_GITHUB_API_URL` points at GitHub Enterprise Server.

Weirkey dispatches the workflow in `config.workflow` (default `weirkey.yml`) on `ref` with the
inputs `weirkey_run`, `weirkey_run_key` and `workspace`. The workflow runs `terraform init`, then the
`actions/terraform` step, which plans only the approved addresses, has Weirkey check the plan,
and applies it only if Weirkey accepts it. Start from
[`examples/github-actions/weirkey.yml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/github-actions/weirkey.yml). Put
`WEIRKEY_RUNNER_TOKEN` and the cloud credentials in a GitHub environment whose deployment
branches are limited to `ref`: the step reports its branch, but only the environment stops a
workflow on another branch from using the token. A pipeline that hasn't reported a plan
within the window, or hasn't started its apply, is cancelled. One request runs per directory
at a time. The example runs on an ephemeral self-hosted runner labelled `weirkey`, not on `ubuntu-latest`:
GitHub-hosted runners give the job passwordless `sudo`, so they can't keep the runner token from
Terraform (see **Runners without root** above).

## GitLab CI

```json
{"runner": "gitlab-ci", "repository": "acme/platform/infra", "ref": "main", "workspace": "live/payments"}
```

`repository` is the project path and `workspace` the directory of the configuration. Set
`WEIRKEY_GITLAB_TOKEN` to a project or group access token with the `api` scope and a role that
may run pipelines on `ref`, and `WEIRKEY_RUNNER_TOKEN`; `WEIRKEY_GITLAB_URL` points at a
self-managed GitLab.

Weirkey starts a pipeline on `ref` with the pipeline inputs `weirkey_run`, `weirkey_run_key` and
`workspace`
(GitLab 17.10 or later). Its `weirkey` job runs `terraform init`, then `weirkey terraform run`,
which works as on GitHub Actions. Start from
[`examples/gitlab-ci/weirkey.gitlab-ci.yml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/gitlab-ci/weirkey.gitlab-ci.yml) and
commit a `weirkey-requirements.txt` (below). Make
`ref` a protected branch and store `WEIRKEY_RUNNER_TOKEN` and the cloud credentials as
protected, masked variables, so pipelines on other branches and from forks never get them.
GitLab gives protected variables to every protected branch and tag, so make `ref` the
project's only protected ref, or keep the configuration in a project used only by Weirkey. On
GitLab Premium, you can instead scope the variables to the job's `weirkey` environment and
protect that environment so only `ref`'s maintainers can deploy to it.

The job that gets `WEIRKEY_RUNNER_TOKEN` installs the SDK from PyPI, so the example pipelines
install only the exact versions and hashes in a `weirkey-requirements.txt` at the root of the
repository, as wheels and into a fresh venv on every run
(`pip install --require-hashes --only-binary :all: --no-deps`). A new release of the SDK or any
of its dependencies then never runs with the token. Generate the file for an exact Weirkey
release that has `weirkey terraform run`, commit it, and review its diff whenever you change the
release:

```sh
echo 'weirkey==RELEASE_VERSION' |
  uv pip compile --universal --generate-hashes --python-version 3.12 - -o weirkey-requirements.txt
```

## Azure DevOps Pipelines

```json
{"runner": "azure-devops", "organization": "acme", "project": "Platform", "pipeline": 12, "ref": "main", "workspace": "live/payments"}
```

`pipeline` is the numeric ID of the pipeline and `workspace` the directory of the
configuration. Set `WEIRKEY_AZURE_DEVOPS_TOKEN` to a personal access token or a service
principal's Entra token with the Build (Read & execute) scope that may run that pipeline, and
`WEIRKEY_RUNNER_TOKEN`; `WEIRKEY_AZURE_DEVOPS_URL` points at Azure DevOps Server, where
`organization` is the collection.

Weirkey runs the pipeline on `ref` with the runtime parameters `weirkey_run` and `workspace`, and
the secret variable `weirkey_run_key`. In the pipeline's Variables, add `weirkey_run_key` with an
empty value, and check "Keep this value secret" and "Let users override this value when running
this pipeline"; don't define it in the YAML, which can't be overridden at queue time.
Its job runs `terraform init`, then `weirkey terraform run`, which works as on GitHub Actions.
Start from
[`examples/azure-devops/weirkey.azure-pipelines.yml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/azure-devops/weirkey.azure-pipelines.yml)
and commit `weirkey-requirements.txt` as for GitLab CI.
Keep `WEIRKEY_RUNNER_TOKEN` and the cloud credentials in the `weirkey` variable group and
service connections, and give each a Branch control check that allows only `ref`: anyone who
can edit a pipeline on another branch could otherwise use them. Azure DevOps passes secret
variables to a step only when they are mapped, so map each secret cloud credential in the
step's `env` too, as the template's comments show.

## Jenkins

```json
{"runner": "jenkins", "job": "infra/weirkey", "ref": "main", "workspace": "live/payments"}
```

`job` is the job's full name, with its folders, and `workspace` the directory of the
configuration. Set `WEIRKEY_JENKINS_URL`, and `WEIRKEY_JENKINS_USER` and
`WEIRKEY_JENKINS_TOKEN` to a Jenkins user and its API token with Job/Read, Job/Build and
Job/Cancel on the job, and `WEIRKEY_RUNNER_TOKEN`.

Weirkey builds the job with the parameters `weirkey_run`, `weirkey_run_key` (a password
parameter) and `weirkey_workspace`. Its
Jenkinsfile checks out `ref`, runs `terraform init`, then `weirkey terraform run`, which works as
on GitHub Actions. Start from [`examples/jenkins/Jenkinsfile`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/jenkins/Jenkinsfile) in
a Pipeline job (not a multibranch one) that reads the Jenkinsfile from `ref` only, and commit
`weirkey-requirements.txt` as for GitLab CI. Keep the
`weirkey-runner-token` credential and the cloud credentials in a folder that holds only this
job, and let only administrators configure the job or replay its builds: either lets someone
run their own script with the credentials.

## Bitbucket Pipelines

```json
{"runner": "bitbucket-pipelines", "repository": "acme/infra", "ref": "main", "workspace": "live/payments"}
```

`repository` is `workspace/repo_slug` and `workspace` the directory of the configuration. Set
`WEIRKEY_BITBUCKET_TOKEN` to a repository, project or workspace access token with the
`pipeline:write` scope, and `WEIRKEY_RUNNER_TOKEN`. For an Atlassian API token instead, also set
`WEIRKEY_BITBUCKET_USER` to its account's email.

Weirkey runs the custom pipeline `weirkey` on `ref` with the variables `WEIRKEY_RUN_ID`,
`WEIRKEY_RUN_KEY` and `WEIRKEY_WORKSPACE`. Its step runs `terraform init`, then `weirkey terraform run`, which works as
on GitHub Actions. Start from
[`examples/bitbucket-pipelines/bitbucket-pipelines.yml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/bitbucket-pipelines/bitbucket-pipelines.yml),
set `WEIRKEY_API_URL` in it and commit `weirkey-requirements.txt` as for GitLab CI. Keep
`WEIRKEY_RUNNER_TOKEN` and the cloud credentials as secured variables of the step's `weirkey` deployment environment, never as
repository or workspace variables, which every pipeline gets. On Bitbucket Premium, allow
deployments to that environment only from `ref` and only by admins, and give Weirkey's token
admin rights; otherwise anyone who can push to `ref` or run its pipelines can use them, so keep
the configuration in a repository used only by Weirkey. Bitbucket pauses a second deployment
to an environment until someone resumes it, so Weirkey runs one request per repository at a time
and refuses others until it finishes.

## CircleCI

```json
{"runner": "circleci", "repository": "gh/acme/infra", "ref": "main", "workspace": "live/payments"}
```

`repository` is the project slug from Project Settings and `workspace` the directory of the
configuration. Projects in GitHub App organizations have slugs like
`circleci/<org id>/<project id>` and also need `definition`, the pipeline definition's ID from
Project Settings > Pipelines; setting it elsewhere uses CircleCI's newer trigger API. CircleCI's
API can't trigger pipelines of GitLab projects, so use the GitLab CI runner for those. Set
`WEIRKEY_CIRCLECI_TOKEN` to a personal API token of a user who may trigger the project's
pipelines, and `WEIRKEY_RUNNER_TOKEN`; `WEIRKEY_CIRCLECI_URL` points at CircleCI Server, which
needs no `definition`.

Weirkey triggers a pipeline on `ref` with the pipeline parameters `weirkey_run`,
`weirkey_run_key` and `workspace`. Its `weirkey` workflow runs only for API triggers with a run ID, and its job runs
`terraform init`, then `weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/circleci/config.yml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/circleci/config.yml), set `WEIRKEY_API_URL` in it and
commit `weirkey-requirements.txt` as for GitLab CI. Keep `WEIRKEY_RUNNER_TOKEN` and the cloud credentials in the job's
`weirkey` context, never in project environment variables, which every job gets. Restrict the
context to this project and give it an expression restriction that allows only `ref`, such as
`pipeline.git.branch == "main"`. GitHub App projects can run the configuration from one branch
against a checkout of another, so add `and pipeline.config.ref == "refs/heads/main"` there.
Anyone who can push to `ref` can still use the context, so protect `ref`.

## AWS CodeBuild

```json
{"runner": "aws-codebuild", "project": "weirkey-infra", "region": "us-east-1", "ref": "main", "workspace": "live/payments"}
```

Weirkey starts a build of the CodeBuild `project` on `ref`, with the environment variables
`WEIRKEY_RUN_ID`, `WEIRKEY_RUN_KEY` and `WEIRKEY_WORKSPACE`. The buildspec runs `terraform init`, then
`weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/aws-codebuild/buildspec.yml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/aws-codebuild/buildspec.yml), set
`WEIRKEY_API_URL` and the runner token's secret in it, and commit `weirkey-requirements.txt` as
for GitLab CI. Weirkey uses AWS's
default credentials, such as IRSA on its service account, and needs only `codebuild:StartBuild`
and `codebuild:StopBuild` on the project; set `WEIRKEY_RUNNER_TOKEN` too. Set the project's build
timeout long enough for a slow apply.

The build gets its cloud credentials from the project's service role and the runner token from
Secrets Manager. Whoever can start a build of the project can change its branch, buildspec and
variables, and so use both. Allow only Weirkey's role to call `codebuild:StartBuild`,
`codebuild:StartBuildBatch`, `codebuild:RetryBuild`, `codebuild:RetryBuildBatch`,
`codebuild:UpdateProject` and `codebuild:CreateWebhook` on it, give the project no webhook, and
protect `ref`.

## Google Cloud Build

```json
{"runner": "google-cloud-build", "project": "acme-infra", "location": "global", "trigger": "0e5f6a1b-2c3d-4e5f-8a9b-0c1d2e3f4a5b", "ref": "main", "workspace": "live/payments"}
```

Weirkey runs the manual trigger `trigger` (its ID) on `ref`, with the substitutions
`_WEIRKEY_RUN_ID`, `_WEIRKEY_RUN_KEY` and `_WEIRKEY_WORKSPACE`. The build config runs `terraform init`, then
`weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/google-cloud-build/cloudbuild.yaml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/google-cloud-build/cloudbuild.yaml),
set `WEIRKEY_API_URL` and the runner token's secret in it, and commit `weirkey-requirements.txt`
as for GitLab CI. Turn off the trigger's approval requirement, since Weirkey's approval replaces it. Weirkey uses Google's
Application Default Credentials, such as Workload Identity on its service account, which need
`roles/cloudbuild.builds.editor` on the project and permission to act as the trigger's service
account; set `WEIRKEY_RUNNER_TOKEN` too.

The build gets its cloud credentials from the trigger's service account and the runner token
from Secret Manager. Whoever can run the trigger or start builds in the project can change its
branch and substitutions, and so use both. Keep the trigger in a project where only Weirkey may
create builds, give nobody else permission to act as the trigger's service account, use a manual
trigger rather than one that runs on pushes, and protect `ref`.

## Buildkite

```json
{"runner": "buildkite", "repository": "acme/infra", "ref": "main", "workspace": "live/payments"}
```

`repository` is the organization and pipeline slugs. Weirkey creates a build of the pipeline on
`ref`, with the build environment variables `WEIRKEY_RUN_ID`, `WEIRKEY_RUN_KEY` and
`WEIRKEY_WORKSPACE`. Its step
runs `terraform init`, then `weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/buildkite/pipeline.yml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/buildkite/pipeline.yml), set `WEIRKEY_API_URL` in it
and commit `weirkey-requirements.txt` as for GitLab CI. Set `WEIRKEY_BUILDKITE_TOKEN` to an API access token, of a user
used only by Weirkey, with the `write_builds` scope, and set `WEIRKEY_RUNNER_TOKEN`.

Keep the runner token and cloud credentials in Buildkite secrets (agent 3.106 or later) whose
access policy allows only this pipeline, `ref`, and builds Weirkey's user created:

```yaml
- pipeline_slug: "infra"
  build_branch: "main"
  build_creator: "weirkey@acme.example"
```

Anyone who can create builds of the pipeline can set its environment, so the policy, not the
build's variables, is what keeps the credentials to Weirkey's builds. Don't give the agents cloud
credentials themselves, such as an instance role: any build of the pipeline, on any branch,
could use them.

## TeamCity

```json
{"runner": "teamcity", "build_configuration": "Infra_Weirkey", "ref": "main", "workspace": "live/payments"}
```

`build_configuration` is the build configuration's full ID, shown in its General settings; TeamCity
prefixes the example's `Weirkey` with the project ID. Weirkey queues a build of it on `ref`, with the
build parameters `env.WEIRKEY_RUN_ID`, `env.WEIRKEY_RUN_KEY` (a password parameter) and
`env.WEIRKEY_WORKSPACE`. Its
step runs
`terraform init`, then `weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/teamcity/`](https://github.com/Worked-Fine-In-Dev/weirkey/tree/main/examples/teamcity): put both files in `.teamcity/`, set `WEIRKEY_API_URL`
in `weirkey.sh`, and commit `weirkey-requirements.txt` as for GitLab CI. Give the VCS root a branch
specification such as `+:refs/heads/*`, so the build's branch name is `ref` itself. Set
`WEIRKEY_TEAMCITY_URL`, `WEIRKEY_TEAMCITY_TOKEN` (an access token of a user only Weirkey uses)
and `WEIRKEY_RUNNER_TOKEN`.

Anyone who may run builds of the configuration can start a custom build with any branch and
parameters, and so can use its runner token and cloud credentials. Keep the configuration in a
project where only Weirkey's user has the Run build permission, and only admins can edit
settings or push to `ref` and the versioned-settings branch: the build runs the step and
Terraform code from `ref` with those credentials.

## Tekton

```json
{"runner": "tekton", "namespace": "weirkey-terraform", "pipeline": "weirkey", "service_account": "terraform", "in_cluster": true, "ref": "main", "workspace": "live/payments"}
```

Weirkey creates a PipelineRun of the Pipeline, run as `service_account`, with the params
`revision` (`ref`), `weirkey-run-id`, `weirkey-run-key` and `weirkey-workspace`. Its step clones the repository
at `revision`, then runs `terraform init` and `weirkey terraform run`, which works as on GitHub
Actions. Start from [`examples/tekton/pipeline.yaml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/tekton/pipeline.yaml): set the
image, the repository URL and `WEIRKEY_API_URL`, commit `weirkey-requirements.txt` to that
repository as for GitLab CI, and create the Secret `weirkey-runner` with the runner token.
Weirkey reaches the cluster in-cluster (`"in_cluster": true`, with the chart's
`rbac.tektonNamespaces`) or through `WEIRKEY_KUBECONFIG` and `context`; it needs only `get` on
Pipelines and `create` and `patch` on PipelineRuns. Set `WEIRKEY_TEKTON_DASHBOARD_URL` to link runs
to the Tekton Dashboard.

Anyone who can create PipelineRuns, TaskRuns or Pods in the namespace, or read its Secrets, can
use the runner token and the service account's cloud identity. Keep the Pipeline in a
namespace where only Weirkey creates PipelineRuns, only admins can edit Pipelines, and nothing
else runs, and let only admins push to `ref`. Give the cloud identity (IRSA, Workload Identity)
to `service_account` only.

## Argo Workflows

```json
{"runner": "argo", "namespace": "weirkey-terraform", "template": "weirkey", "in_cluster": true, "ref": "main", "workspace": "live/payments"}
```

Weirkey creates a Workflow from the WorkflowTemplate `template`, with the parameters `revision`
(`ref`), `weirkey-run-id`, `weirkey-run-key` and `weirkey-workspace`. The template sets the service account, which the example also lets Argo's executor record step
results with, and its
step clones the repository at `revision`, then runs `terraform init` and `weirkey terraform run`,
which works as on GitHub Actions. Start from
[`examples/argo/workflow-template.yaml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/argo/workflow-template.yaml): set the image,
the repository URL and `WEIRKEY_API_URL`, commit `weirkey-requirements.txt` to that repository
as for GitLab CI, and create the Secret `weirkey-runner` with the runner token. Weirkey reaches
the cluster as for Tekton, with the chart's `rbac.argoNamespaces`; it needs only `get` on
WorkflowTemplates and `create` and `patch` on Workflows. It sets only fields that Argo's
`templateReferencing: Strict` allows, so turn that on in the controller to stop Workflows
overriding the template's service account. If the controller has an `instanceID`, set it as
`instance_id` so Workflows carry its label. Set `WEIRKEY_ARGO_URL` to the Argo Server UI to link
runs to it.

Anyone who can create Workflows, Pods or other templates in the namespace, or read its Secrets,
can use the runner token and the service account's cloud identity. Keep the template in a
namespace where only Weirkey creates Workflows, only admins can edit WorkflowTemplates, and
nothing else runs, and let only admins push to `ref`. Give the cloud identity (IRSA, Workload
Identity) to the template's service account only.

## Harness

```json
{"runner": "harness", "account": "abc123XYZ", "org": "default", "project": "infra", "pipeline": "weirkey", "ref": "main", "workspace": "live/payments"}
```

`account`, `org`, `project` and `pipeline` are the Harness identifiers. Weirkey executes the CI
pipeline with runtime inputs: the codebase builds branch `ref`, and the pipeline variables
`weirkey_run_id` and `weirkey_workspace` carry the run. Its step runs `terraform init`, then
`weirkey terraform run`, which works as on GitHub Actions. Start from
[`examples/harness/pipeline.yaml`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/examples/harness/pipeline.yaml), and set `WEIRKEY_API_URL`,
the connector and the build infrastructure in it. Commit `weirkey-requirements.txt` as for GitLab
CI, and `weirkey-uv-requirements.txt` for the uv the step bootstraps its Python with:

```sh
echo 'uv==0.13.15' |
  uv pip compile --universal --generate-hashes - -o weirkey-uv-requirements.txt
```

Set `WEIRKEY_HARNESS_TOKEN` to an API key token of a service account used only by Weirkey, with
Pipeline Execute on this pipeline only, and set `WEIRKEY_RUNNER_TOKEN`. For self-managed Harness,
set `WEIRKEY_HARNESS_URL`.

Anyone who can execute the pipeline can choose its branch and variables, and so can use the
runner token and cloud credentials. Give Pipeline Execute on it only to Weirkey's service account,
and Pipeline Edit only to admins. Keep the runner token and cloud credentials in secrets and
connectors of a project only this pipeline uses, and protect `ref` so only admins can push to it.

## Flux (Tofu Controller) (experimental)

```json
{"runner": "flux", "namespace": "flux-system", "terraform": "payments", "workspace": "live/payments", "in_cluster": true}
```

For Terraform run by Flux's [Tofu Controller](https://flux-iac.github.io/tofu-controller/),
Weirkey approves the controller's plan instead of starting a run. `terraform` names a
`Terraform` object (`infra.contrib.fluxcd.io/v1alpha2`) in `namespace`, whose `spec.path` must
be `workspace`. The object needs `spec.storeReadablePlan: json` and no `approvePlan: auto`,
`disable` or `force`, so the controller plans and holds each plan until it's approved. After approval, Weirkey:
1. Clears any earlier `spec.approvePlan`, requests a reconcile and waits for the controller to
   finish planning.
2. Reads the pending plan's JSON from the `tfplan-<workspace>-<name>.json` Secret and checks
   every change, as for the other runners. The whole plan must fit the approval: the controller
   plans everything at the source revision, not just the approved resources.
3. Only then sets `spec.approvePlan` to that plan's ID, with the object's resource version as a
   precondition, so a plan made after the check is checked again rather than approved. A plan
   that doesn't match stays pending and unapproved. `terraform.plan` never approves.
4. Reports the controller's apply, which it never cancels, and clears `spec.approvePlan` once
   the apply ends, so no later plan at the same revision can reuse the approval. It also clears
   it when it stops watching first or a request fails, but an apply the controller already
   started goes on, so the request then fails with "outcome unknown" and says to check the
   object's status. If clearing fails, the error says to remove `spec.approvePlan` by hand, and
   the sweeper keeps trying. Weirkey records each approval in its database before making it, so
   if the server stops while watching (a pod restart), the sweeper or the next server start
   clears an approval no run has watched for 90 seconds, unless the object holds another plan
   by then, and logs `terraform.approval_withdrawn` in the evidence log.

The controller keeps the state, the runner pods and the cloud credentials. Weirkey may only get
and patch that one object and get its JSON plan Secret (the Helm chart's `rbac.fluxTerraforms`).
Anyone else who can patch the object, or push to its source, can approve or change what is
planned; give that only to admins. Plans over 1 MB, which the controller splits across Secrets,
are refused.

**Experimental: weaker guarantee.** The controller makes a new plan just before it applies,
and a plan ID names the source revision, not the plan's content. If the cloud changes between
Weirkey's check and that last plan, the controller applies the new plan under the approval.
Weirkey can't close this gap from outside the controller. Use this runner only where the
resources aren't changed outside Terraform, or use another runner for "only what was approved".
