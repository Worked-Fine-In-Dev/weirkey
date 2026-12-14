# Development

```bash
uv sync
uv run pre-commit install
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy server/src sdk-python/src
# Against Postgres:
WEIRKEY_TEST_DATABASE_URL=postgresql+psycopg://weirkey:weirkey@localhost:5432/weirkey uv run pytest
# Policies, and the API against a local OPA server:
opa test policies
opa run --server policies &  WEIRKEY_TEST_OPA_URL=http://localhost:8181 uv run pytest server/tests/test_policy.py
# The Kubernetes and cloud controller executors against a real cluster (kind):
kind create cluster --name weirkey
WEIRKEY_TEST_KUBECONFIG=~/.kube/config uv run pytest server/tests/test_k8s.py server/tests/test_controllers.py
# The web UI (TypeScript in web/, compiled into server/src/weirkey_server/static/):
(cd web && npm ci && npm run typecheck && npm test && npm run build)
# New migration after changing models:
uv run alembic -c server/alembic.ini revision --autogenerate -m "describe change"
```

Layout:

| Path | What it is |
|---|---|
| `server/` | `weirkey-server`: the control plane, its migrations, tests and container image |
| `sdk-python/` | `weirkey` on PyPI: the `weirkey` CLI, with only `httpx` and `typer` as dependencies |
| `policies/` | Starter Rego policy packs |
| `web/` | The web UI's TypeScript source; `npm run build` writes the files `weirkey-server` serves at `/ui/` |
| `docker-compose.yml` | Local stack: API, Postgres, OPA |

Inside `server/src/weirkey_server/`: `models.py` (data model), `lifecycle.py` (request state
machine), `evidence.py` (hash chain), `policy.py` (policy engine interface), `intake.py` (AI
proposers), `slack.py` (approval cards, signatures), `execution.py` (issue/revoke/sweep),
`k8s.py` (Kubernetes executor), `terraform/` (Terraform executor and runners), `api/` (FastAPI routes). The CLI is
`sdk-python/src/weirkey/cli.py`.
