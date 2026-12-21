# Quickstart: 5 minutes

You'll run Weirkey, let an AI agent ask for a restart in plain language, watch policy send it to
a human, have a second person approve it, and read the evidence. The last step makes the change
on a local Kubernetes cluster.

Needs [uv](https://docs.astral.sh/uv/getting-started/installation/), [GitHub CLI](https://cli.github.com/) (`gh`), Docker, `curl`, `openssl` and `jq`.
The last step also needs [kind](https://kind.sigs.k8s.io/) and `kubectl`.

## 1. Start the server

```bash
cd "$(mktemp -d)"   # a new database each time: it is signed with this run's evidence key
export WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=$(openssl rand -hex 32)
export WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
WEIRKEY_VERSION=0.4.0
curl -fsSLO https://github.com/Worked-Fine-In-Dev/weirkey/releases/download/v$WEIRKEY_VERSION/weirkey-server-requirements.txt   # exact, hashed versions
gh attestation verify weirkey-server-requirements.txt --repo Worked-Fine-In-Dev/weirkey \
    --signer-workflow Worked-Fine-In-Dev/weirkey/.github/workflows/release.yml \
    --source-ref "refs/tags/v$WEIRKEY_VERSION" \
  && uv venv -q --python '>=3.12' && uv pip install -q --require-hashes -r weirkey-server-requirements.txt
# Keycloak, an open-source OpenID Connect provider, so admins can sign in once the bootstrap
# token is gone. It needs https, so make a CA and a localhost certificate for it first.
mkdir oidc && cat > oidc/openssl.cnf <<'EOF'
[req]
distinguished_name = dn
prompt = no
[dn]
[ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign
subjectKeyIdentifier = hash
[tls]
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost
authorityKeyIdentifier = keyid
EOF
ec=(-newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -config oidc/openssl.cnf)
openssl req -x509 "${ec[@]}" -extensions ca -set_serial 0x$(openssl rand -hex 16) -days 30 -subj "/CN=Weirkey trial CA" -keyout oidc/ca.key -out oidc/ca.pem
openssl req "${ec[@]}" -subj /CN=localhost -keyout oidc/tls.key -out oidc/tls.csr
openssl x509 -req -in oidc/tls.csr -CA oidc/ca.pem -CAkey oidc/ca.key -extfile oidc/openssl.cnf -extensions tls -set_serial 0x$(openssl rand -hex 16) -days 30 -out oidc/tls.pem
rm oidc/ca.key && chmod 644 oidc/tls.key   # the CA signs nothing else; Keycloak runs as another user
cat "$(.venv/bin/python -m certifi)" oidc/ca.pem > oidc/ca-bundle.pem   # public roots plus the trial CA
cat > oidc/weirkey-realm.json <<'EOF'
{
  "realm": "weirkey",
  "enabled": true,
  "accessTokenLifespan": 3600,
  "clients": [
    {"clientId": "weirkey", "publicClient": true, "fullScopeAllowed": false, "standardFlowEnabled": true, "directAccessGrantsEnabled": true, "redirectUris": ["http://localhost:8000/ui/"], "webOrigins": ["http://localhost:8000"], "attributes": {"oauth2.device.authorization.grant.enabled": "true", "pkce.code.challenge.method": "S256"}}
  ],
  "users": [
    {"id": "7d3f1c2a-5b8e-4a6d-9c0f-1e2a3b4c5d01", "username": "ops", "email": "ops@example.com", "emailVerified": true, "firstName": "Ops", "lastName": "Admin", "enabled": true, "credentials": [{"type": "password", "value": "ops-trial-password", "temporary": false}]},
    {"id": "7d3f1c2a-5b8e-4a6d-9c0f-1e2a3b4c5d02", "username": "sec", "email": "sec@example.com", "emailVerified": true, "firstName": "Sec", "lastName": "Admin", "enabled": true, "credentials": [{"type": "password", "value": "sec-trial-password", "temporary": false}]}
  ]
}
EOF
docker run -d --rm --name weirkey-keycloak -p 127.0.0.1:8443:8443 \
  -e KC_HOSTNAME=https://localhost:8443 -e KC_HTTP_ENABLED=false \
  -e KC_HTTPS_CERTIFICATE_FILE=/opt/keycloak/conf/trial/tls.pem \
  -e KC_HTTPS_CERTIFICATE_KEY_FILE=/opt/keycloak/conf/trial/tls.key \
  -v "$PWD/oidc/tls.pem:/opt/keycloak/conf/trial/tls.pem:ro" -v "$PWD/oidc/tls.key:/opt/keycloak/conf/trial/tls.key:ro" \
  -v "$PWD/oidc/weirkey-realm.json:/opt/keycloak/data/import/weirkey-realm.json:ro" \
  quay.io/keycloak/keycloak:26.8.3@sha256:d4b6ba7b426d96b94d4b47d631d6eaa435c86a4857785491522aec92c51bc222 start-dev --import-realm
export WEIRKEY_OIDC_ISSUER=https://localhost:8443/realms/weirkey WEIRKEY_OIDC_CLIENT_ID=weirkey
curl -sSf --cacert oidc/ca.pem --retry 120 --retry-delay 1 --retry-all-errors -o /dev/null $WEIRKEY_OIDC_ISSUER/.well-known/openid-configuration
SSL_CERT_FILE=oidc/ca-bundle.pem .venv/bin/weirkey-server > weirkey.log 2>&1 &
curl -sSf --retry 120 --retry-delay 1 --retry-connrefused localhost:8000/healthz || tail weirkey.log
export WEIRKEY_TOKEN=$WEIRKEY_BOOTSTRAP_ADMIN_TOKEN   # CLI default: localhost:8000
```

The requirements file pins the server and every dependency to the versions the release was
tested with, and their hashes. The server keeps its data in `weirkey.db` in that new directory. API docs are at
<http://localhost:8000/docs>. Keycloak stands in for your identity provider with two users,
`ops` and `sec`, whose passwords are in the realm file. Its image is pinned by digest. Use it
only for a trial like this one, and point `WEIRKEY_OIDC_ISSUER` at your own provider anywhere
else: Okta, Entra ID, Google, Auth0, PingOne or your own Keycloak ([OIDC sign-in](guides/oidc.md)).

## 2. Add a system, two admins, two people and an agent

The bootstrap token only creates the first admins, each linked to their sign-in, the `sub` claim
Keycloak puts in their ID token (the user IDs in the realm file):

```bash
uvx weirkey systems add staging-cluster --kind kubernetes --environment staging
uvx weirkey actors add ops --admin --external-id oidc:7d3f1c2a-5b8e-4a6d-9c0f-1e2a3b4c5d01
uvx weirkey actors add sec --admin --external-id oidc:7d3f1c2a-5b8e-4a6d-9c0f-1e2a3b4c5d02
```

Now retire the bootstrap admin. Whoever holds its token could act as every admin it set up, so
while it is set, nothing can be approved that it set up on both sides. Restart the server
without it. Weirkey revokes every token the bootstrap token minted, directly or through the
admins it created, including the ones the commands above printed, so `ops` and `sec` sign in:

```bash
kill %1; wait %1; unset WEIRKEY_BOOTSTRAP_ADMIN_TOKEN
SSL_CERT_FILE=oidc/ca-bundle.pem .venv/bin/weirkey-server >> weirkey.log 2>&1 &
curl -sSf --retry 120 --retry-delay 1 --retry-connrefused localhost:8000/healthz || tail weirkey.log
sign_in() {  # the trial realm allows password sign-in from scripts; yours won't need it
  curl -sSf --cacert oidc/ca.pem -d grant_type=password -d client_id=weirkey -d scope=openid \
    -d username=$1 -d password=$1-trial-password $WEIRKEY_OIDC_ISSUER/protocol/openid-connect/token | jq -r .id_token
}
export WEIRKEY_TOKEN=$(sign_in ops)
DANA=$(uvx weirkey actors add dana --json)
BOT=$(uvx weirkey actors add dana-bot --kind agent --owner $(jq -r .id <<<"$DANA") --json | jq -r .token)
DANA=$(jq -r .token <<<"$DANA")
LEE=$(WEIRKEY_TOKEN=$(sign_in sec) uvx weirkey actors add lee --approver --json | jq -r .token)
```

Dana is a developer, Lee may approve other people's requests, and `dana-bot` is an AI agent that
acts for Dana. Every agent has a human owner. Whoever issues a token could use it, so Lee's comes
from a second admin, `sec`: had `ops` issued both Lee's and the bot's, Lee couldn't approve the
bot's requests. People sign in with `weirkey login` instead (`SSL_CERT_FILE=oidc/ca-bundle.pem uvx weirkey login`
here), which opens your provider's page in a browser.

## 3. The agent asks in plain language

```bash
WEIRKEY_TOKEN=$BOT uvx weirkey ask "restart the payments deployment in staging"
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
REQ=$(WEIRKEY_TOKEN=$BOT uvx weirkey list --json | jq -r '.[0].id')
WEIRKEY_TOKEN=$DANA uvx weirkey approve $REQ    # error: 403: segregation of duties: ...
WEIRKEY_TOKEN=$LEE uvx weirkey approve $REQ --comment "go ahead"
```

Dana can't approve what her own agent asked for, and agents can't approve anything. Lee can.

## 5. Read the evidence

```bash
uvx weirkey evidence --request $REQ
uvx weirkey verify      # valid: 17 events checked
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
SYS=$(uvx weirkey systems add kind --kind kubernetes --environment dev --config '{"context": "kind-weirkey"}')
REQ=$(WEIRKEY_TOKEN=$BOT uvx weirkey ask "restart the payments deployment" --system $SYS --json | jq -r .id)
WEIRKEY_TOKEN=$LEE uvx weirkey approve $REQ
WEIRKEY_TOKEN=$BOT uvx weirkey execute $REQ    # status: completed
kubectl --context kind-weirkey get deployment payments -o jsonpath='{.spec.template.metadata.annotations}'
```

Clean up with `kill %1`, `docker rm -f weirkey-keycloak` and `kind delete cluster --name weirkey`.

## Next

- Connect an agent: [MCP server](guides/mcp.md) for Claude, Cursor and other MCP clients, or
  the [Python SDK](guides/sdk-python.md).
- Gate a deploy in CI with the [GitHub Action](guides/github-action.md).
- Approve from [Slack](guides/slack.md).
- Run it for your team: [Install](deploy/install.md) with Docker Compose or Helm, and turn on
  the starter [policy](guides/policy.md).
