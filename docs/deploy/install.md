# Install

Every option needs two secrets of at least 32 characters: the bootstrap admin token and the
evidence key. The server refuses to start without the evidence key. Keep it: changing it makes
the existing evidence fail verification. Use the bootstrap admin token only to create the first
admins, in this order:

1. Configure [OIDC sign-in](../guides/oidc.md) (`WEIRKEY_OIDC_ISSUER`, `WEIRKEY_OIDC_CLIENT_ID`).
2. Create the first admins with the bootstrap token.
3. Link each to their sign-in: `weirkey actors add ops --admin --external-id oidc:<their sub>`.
4. Unset `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN` and restart. With Docker Compose, run
   `docker compose up -d` again without it; with Helm, `helm upgrade` with
   `--reuse-values --set secrets.WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=`.
5. The admins sign in with `weirkey login`.

While the token is set, nothing it set up on both the request's and the approver's side can be
approved. Unsetting it revokes every token it minted, directly or through the admins it
created, so from then on admins get credentials only by signing in. If OIDC isn't configured or
no admin is linked to a sign-in, nobody can: the server logs a warning on every start, and you
recover by setting the token again (a new value), linking the admins and unsetting it
([Security](../security.md)).

No identity provider yet? With `WEIRKEY_ALLOW_ENROLLED_TOKENS=true`, each first admin makes their
own token with `weirkey token new` and you enroll only its SHA-256 in step 3
(`weirkey actors add ops --admin --token-sha256 <sha256>`). It's off by default because one
person can enroll several admins and approve their own requests; read
[Signing in without OIDC](../security.md#signing-in-without-oidc) and switch to OIDC when you can.

## From PyPI

Requires Python 3.12 or newer and the [GitHub CLI](https://cli.github.com/) (`gh`). For production, use the [container image](#docker) or the
[Helm chart](#helm): both install the exact dependency versions the release was tested with.

To install from PyPI with those same versions, use the hashed requirements file each release
publishes. It pins `weirkey-server` and every dependency to one version and lists their
SHA-256 hashes, so pip refuses any file that isn't the one the release was built and tested with:

```bash
WEIRKEY_VERSION=0.4.0
curl -fsSLO https://github.com/Worked-Fine-In-Dev/weirkey/releases/download/v$WEIRKEY_VERSION/weirkey-server-requirements.txt
gh attestation verify weirkey-server-requirements.txt --repo Worked-Fine-In-Dev/weirkey \
    --signer-workflow Worked-Fine-In-Dev/weirkey/.github/workflows/release.yml \
    --source-ref "refs/tags/v$WEIRKEY_VERSION" \
  && python3 -m venv weirkey-server \
  && weirkey-server/bin/pip install --require-hashes --no-deps -r weirkey-server-requirements.txt
```

`gh attestation verify` checks that `release.yml` made the file on the version's tag, and the
install runs only if it did. Set `WEIRKEY_VERSION` to the release you want (0.4.0 and later).

`weirkey-server` applies migrations, then serves on port 8000, with SQLite at `./weirkey.db`:

```bash
export WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=$(openssl rand -hex 32) WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
weirkey-server/bin/weirkey-server
```

A plain `pip install` or `uvx` of `weirkey-server` ignores that file and installs the newest
release of every dependency on the day you run it, so keep it to throwaway trials.

The CLI, Python SDK and MCP server are a separate, lightweight package: `pip install weirkey`.

Every option enables all built-in connectors unless you set `WEIRKEY_CONNECTORS`; see
[Choose connectors](connectors.md) to run only the integrations you use.

## Docker

SQLite lives in the `weirkey-data` volume; set `WEIRKEY_DATABASE_URL` for Postgres.

```bash
docker run -p 8000:8000 -e WEIRKEY_BOOTSTRAP_ADMIN_TOKEN -e WEIRKEY_EVIDENCE_KEY \
  -v weirkey-data:/app/data ghcr.io/worked-fine-in-dev/weirkey-server:latest
```

## Docker Compose

From a checkout, with Postgres and OPA, using the same two variables plus a Postgres password:

```bash
export WEIRKEY_POSTGRES_PASSWORD=$(openssl rand -hex 32)
docker compose up --build
```

Only the API is published, on `127.0.0.1:8000`. OPA listens on `127.0.0.1` inside the API
container, because its API is unauthenticated and can replace policies, and Postgres is on an
internal network that only the API joins. A stack whose `pgdata19` volume was created with the
old fixed password keeps that password; set the new one with
`docker compose exec postgres psql -U weirkey -c "ALTER USER weirkey PASSWORD '$WEIRKEY_POSTGRES_PASSWORD'"`.

To try OIDC sign-in before your identity provider is ready, add the trial Keycloak realm with
`-f docker-compose.yml -f docker-compose.keycloak.yml`; see
[Try it with Keycloak](../guides/oidc.md#try-it-with-keycloak).

The Postgres data lives in the `pgdata19` volume. Stacks created before Postgres 19 used
`pgdata` or `pgdata18`, which this release leaves untouched; to keep that data, dump it with the
old image and restore it into the new one.


## Helm

The chart in `charts/weirkey` runs the API plus an OPA sidecar with the starter policies, and
uses SQLite on a volume unless you set `WEIRKEY_DATABASE_URL`:

```bash
export WEIRKEY_BOOTSTRAP_ADMIN_TOKEN=$(openssl rand -hex 32) WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
helm install weirkey oci://ghcr.io/worked-fine-in-dev/charts/weirkey -n weirkey --create-namespace \
  --set secrets.WEIRKEY_BOOTSTRAP_ADMIN_TOKEN="$WEIRKEY_BOOTSTRAP_ADMIN_TOKEN" \
  --set secrets.WEIRKEY_EVIDENCE_KEY="$WEIRKEY_EVIDENCE_KEY" \
  --set 'rbac.namespaces={apps}'   # required: where Weirkey may act; or rbac.clusterWide=true
```

Save `WEIRKEY_EVIDENCE_KEY` somewhere safe. The data volume is kept when you uninstall, and a
reinstall must reuse the same key, or the existing evidence fails verification.

The chart gives Weirkey's ServiceAccount the permissions the Kubernetes executor needs, only in
`rbac.namespaces`, so a system with `{"in_cluster": true}` grants access in the same cluster.
Request ServiceAccounts go in `<release namespace>-access` (`rbac.accessNamespace`), the only
namespace where Weirkey may create tokens. Set `rbac.restartableDeployments` to the deployments
Weirkey may restart (e.g. `--set 'rbac.restartableDeployments={payments}'`); without it Weirkey
gets no patch on deployments and restarts fail with 403. `rbac.allowAllDeploymentRestarts=true`
lets it patch every deployment in `rbac.namespaces` instead, so whoever takes over its pod can
run any image as any ServiceAccount there; the chart refuses it with `rbac.clusterWide=true`.
Upgrading from 0.1 without either setting removes restarts. The upgrade also moves request
ServiceAccounts, so let open log grants expire or cancel them first; Weirkey
can't delete the old ones afterwards, so delete any `weirkey-<request id>` ServiceAccount left in
those namespaces.
`rbac.clusterWide=true` grants them in every namespace, including `kube-system`; avoid it unless
you trust the Weirkey pod as much as a cluster admin. Settings are in
`charts/weirkey/values.yaml`; put real secrets in your own Secret and set `existingSecret`
(the pod doesn't restart when that Secret changes, so run `kubectl rollout restart` after
editing it; with chart-managed secrets, a `helm upgrade` that changes them restarts the pod,
but manifests rendered offline with `helm template`, as GitOps tools do, can't tell, so restart
it yourself there too).
The chart runs `ghcr.io/worked-fine-in-dev/weirkey-server`; use `charts/weirkey` instead of the
`oci://` reference to install from a checkout. `scripts/helm-smoke.sh` installs the chart on kind and walks a
restart and a log request end to end (CI runs it).

## From source

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
export WEIRKEY_EVIDENCE_KEY=$(openssl rand -hex 32)
uv run alembic -c server/alembic.ini upgrade head
uv run uvicorn weirkey_server.main:app --reload
```

API docs are served at `http://localhost:8000/docs` in every setup, and the
[web UI](../guides/web-ui.md) at `/ui/`.
