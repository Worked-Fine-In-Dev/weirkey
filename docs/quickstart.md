# Quickstart: 5 minutes

You'll run Weirkey, let an AI agent ask for a restart in plain language, watch policy send it to
a human, have a second person approve it, and read the evidence. The last step makes the change
on a local Kubernetes cluster.

Needs [uv](https://docs.astral.sh/uv/getting-started/installation/), [GitHub CLI](https://cli.github.com/) (`gh`), `curl`, `openssl` and `jq`.
The optional step 6 also needs Docker, [kind](https://kind.sigs.k8s.io/) and `kubectl`.

## 1. Start the server

```bash
cd "$(mktemp -d)"   # a new database each time: it is signed with this run's evidence key
export WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=$(openssl rand -hex 32)
export WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
export WEIRKEY_ALLOW_ENROLLED_TOKENS=true   # admins sign in without OIDC, for this trial only
WEIRKEY_VERSION=0.4.0
weirkey() { uvx "weirkey@$WEIRKEY_VERSION" "$@"; }   # the CLI from the same release
curl -fsSLO https://github.com/Worked-Fine-In-Dev/weirkey/releases/download/v$WEIRKEY_VERSION/weirkey-server-requirements.txt   # exact, hashed versions
gh attestation verify weirkey-server-requirements.txt --repo Worked-Fine-In-Dev/weirkey \
    --signer-workflow Worked-Fine-In-Dev/weirkey/.github/workflows/release.yml \
    --source-ref "refs/tags/v$WEIRKEY_VERSION" \
  && uv venv -q --python '>=3.12' && uv pip install -q --require-hashes -r weirkey-server-requirements.txt
.venv/bin/weirkey-server > weirkey.log 2>&1 &
curl -sSf --retry 120 --retry-delay 1 --retry-connrefused localhost:8000/healthz || tail weirkey.log
export WEIRKEY_TOKEN=$WEIRKEY_BOOTSTRAP_ADMIN_TOKEN   # CLI default: localhost:8000
```

The requirements file pins the server and every dependency to the versions the release was
tested with, and their hashes. The server keeps its data in `weirkey.db` in that new directory. API docs are at
<http://localhost:8000/docs>. `WEIRKEY_ALLOW_ENROLLED_TOKENS` lets admins sign in with a token
they make themselves, so this trial needs no identity provider. It is off by default: your team
signs in with OIDC instead (step 7).

## 2. Add a system, two admins, two people and an agent

The bootstrap token only creates the first admins. Each admin makes their own token and gives
only its SHA-256, so whoever holds the bootstrap token never has it:

```bash
weirkey systems add staging-cluster --kind kubernetes --environment staging
OPS_NEW=$(weirkey token new)   # ops and sec would each run this on their own machine
SEC_NEW=$(weirkey token new)
field() { awk -v k="$1:" '$1 == k {print $2}'; }
weirkey actors add ops --admin --token-sha256 $(field sha256 <<<"$OPS_NEW")
weirkey actors add sec --admin --token-sha256 $(field sha256 <<<"$SEC_NEW")
```

Now retire the bootstrap admin. Whoever holds its token could act as every admin it set up, so
while it is set, nothing can be approved that it set up on both sides. Restart the server
without it. Weirkey revokes every token the bootstrap token minted, directly or through the
admins it created. It keeps `ops`'s and `sec`'s, since it never had them:

```bash
kill %1; wait %1; unset WEIRKEY_BOOTSTRAP_ADMIN_TOKEN
.venv/bin/weirkey-server >> weirkey.log 2>&1 &
curl -sSf --retry 120 --retry-delay 1 --retry-connrefused localhost:8000/healthz || tail weirkey.log
export WEIRKEY_TOKEN=$(field token <<<"$OPS_NEW")
DANA=$(weirkey actors add dana --json)
BOT=$(weirkey actors add dana-bot --kind agent --owner $(jq -r .id <<<"$DANA") --json | jq -r .token)
DANA=$(jq -r .token <<<"$DANA")
LEE=$(WEIRKEY_TOKEN=$(field token <<<"$SEC_NEW") weirkey actors add lee --approver --json | jq -r .token)
```

Dana is a developer, Lee may approve other people's requests, and `dana-bot` is an AI agent that
acts for Dana. Every agent has a human owner. Whoever issues a token could use it, so Lee's comes
from a second admin, `sec`: had `ops` issued both Lee's and the bot's, Lee couldn't approve the
bot's requests. With OIDC, people sign in with `weirkey login` instead (step 7).

## 3. The agent asks in plain language

```bash
WEIRKEY_TOKEN=$BOT weirkey ask "restart the payments deployment in staging"
```

```text
ccdc3cb5-…  pending_approval
  text:     restart the payments deployment in staging
  action:   kubernetes.rollout_restart on deployment/payments
  duration: 60 min
  proposed: by builtin.rules: matched 'kubernetes.rollout_restart' on staging-cluster
  policy:   require_approval: default policy: every request needs human approval
```

Weirkey turned the text into a narrow scope: one action on one deployment. A restart happens
once, so the duration is how long the approval stays usable (an hour by default); for access
such as "show me the logs of the payments pods for 2 hours" it is how long the credentials last. The
built-in rules did this with no LLM; point `WEIRKEY_LLM_URL` at a model to handle any wording
([AI intake](guides/intake.md)). Without a policy engine, every request needs a human
([Policy](guides/policy.md)).

## 4. A second person approves it

```bash
REQ=$(WEIRKEY_TOKEN=$BOT weirkey list --json | jq -r '.[0].id')
WEIRKEY_TOKEN=$DANA weirkey approve $REQ    # error: 403: segregation of duties: ...
WEIRKEY_TOKEN=$LEE weirkey approve $REQ --comment "go ahead"
```

Dana can't approve what her own agent asked for, and agents can't approve anything. Lee can.

## 5. Read the evidence

```bash
weirkey evidence --request $REQ
weirkey verify      # valid: 15 events checked
```

Every step, from the text to the AI proposal, the policy decision and the approval, is a
separate, hash-chained event. Changing any of them makes `verify` fail.

## 6. Make the change (optional, 2 minutes)

Create a local cluster with a `payments` deployment, register it, and run the same flow to the
end. Weirkey makes the approved change itself; the agent never gets a token that could change
anything else in the deployment.

```bash
kind create cluster --name weirkey
kubectl --context kind-weirkey create deployment payments --image=nginx
SYS=$(weirkey systems add kind --kind kubernetes --environment dev --config '{"context": "kind-weirkey"}')
REQ=$(WEIRKEY_TOKEN=$BOT weirkey ask "restart the payments deployment" --system $SYS --json | jq -r .id)
WEIRKEY_TOKEN=$LEE weirkey approve $REQ
WEIRKEY_TOKEN=$BOT weirkey execute $REQ    # status: completed
kubectl --context kind-weirkey get deployment payments -o jsonpath='{.spec.template.metadata.annotations}'
```

Clean up with `kill %1` and `kind delete cluster --name weirkey`.

## 7. Sign in with OIDC (for your team)

Enrolled tokens are for trying Weirkey. Weirkey can't tell whether `ops` and `sec` are two
people, so whoever enrolls admins could approve their own requests, and nothing checks a second
factor or revokes a token when someone leaves ([Signing in without
OIDC](security.md#signing-in-without-oidc)). For your team, point `WEIRKEY_OIDC_ISSUER` at your
identity provider (Okta, Entra ID, Google, Auth0, PingOne or Keycloak), link the first admins to
their sign-ins with the bootstrap token, and leave `WEIRKEY_ALLOW_ENROLLED_TOKENS` off:
[Install](deploy/install.md). To try sign-in on your laptop first, run the trial Keycloak realm
with Docker Compose: [Try it with Keycloak](guides/oidc.md#try-it-with-keycloak).

## Troubleshooting

- **Port 8000 is already in use.** Start the server on another free port, for example
  `.venv/bin/weirkey-server --port 8001 > weirkey.log 2>&1 &`, and run `export WEIRKEY_API_URL=http://localhost:8001`
  before running the CLI. Use the same port in the health check and API docs URL.
- **The first run is slow or the connection is refused.** `uvx` downloads the packages
  on first use. Wait for the health check in step 1 to succeed. If it still fails,
  check `weirkey.log`.
- **Approval returns 403.** The errors `only humans can approve requests` and
  `segregation of duties: you cannot approve your own request` are expected.
  Use an independent human approver, as shown in step 4.
- **`weirkey verify` fails after restarting.** Existing evidence is signed with the
  original `WEIRKEY_EVIDENCE_KEY`. Keep that key when reusing a database, or start
  each fresh quickstart run in a new directory as shown in step 1.
- **`kind create cluster` fails.** Step 6 requires kind and a running Docker daemon.
  Run `kind version` and `docker info` to check both before creating the cluster.

## Next

- Connect an agent: [MCP server](guides/mcp.md) for Claude, Cursor and other MCP clients, or
  the [Python SDK](guides/sdk-python.md).
- Gate a deploy in CI with the [GitHub Action](guides/github-action.md).
- Approve from [Slack](guides/slack.md).
- Run it for your team: [Install](deploy/install.md) with Docker Compose or Helm, and turn on
  the starter [policy](guides/policy.md).
