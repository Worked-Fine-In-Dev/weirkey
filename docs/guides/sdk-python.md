# Python SDK

`pip install weirkey` gives agents and scripts a client with only `httpx` as a dependency
(plus `typer` for the CLI). It reads `WEIRKEY_API_URL` and `WEIRKEY_TOKEN` like the CLI.
The token is sent only to an `https://` URL, or to `http://` on localhost.

In a cloud job (SageMaker, Vertex AI, Azure ML, Lambda, Cloud Run, ...), set
`WEIRKEY_TOKEN_SECRET` instead of `WEIRKEY_TOKEN`. The job's own cloud identity then reads the
token from the cloud's secret manager, so it never appears in the job's definition or logs:

| Secret manager | `WEIRKEY_TOKEN_SECRET` | Install | The job's identity needs |
|---|---|---|---|
| AWS Secrets Manager | `arn:aws:secretsmanager:<region>:<account>:secret:<name>` | `weirkey[aws]` | `secretsmanager:GetSecretValue` on that secret |
| Google Secret Manager | `projects/<project>/secrets/<name>[/versions/<v>]` (default `latest`) | `weirkey[gcp]` | `roles/secretmanager.secretAccessor` on that secret |
| Azure Key Vault | `https://<vault>.vault.azure.net/secrets/<name>[/<version>]` | `weirkey[azure]` | Key Vault Secrets User, or a `get` secret access policy |

On Azure, `DefaultAzureCredential` picks the identity; set `AZURE_TOKEN_CREDENTIALS=ManagedIdentityCredential`
to use only the compute's managed identity. `WEIRKEY_TOKEN` wins if both are set.

```python
from weirkey import Client, WeirkeyError, scope

with Client() as wk:
    req = wk.request("restart the payments pods in staging", wait=True, timeout=600)
    if req["status"] == "approved":
        wk.execute(req["id"])  # Weirkey restarts it; for log access use wk.credentials(id)
    # or give the scope yourself:
    wk.request(
        system=sys_id, scope=scope("kubernetes.scale", ["deployment/web"], params={"replicas": 3})
    )
```

`wait=True` polls until the request leaves `pending_approval`; it returns `approved`,
`denied`, `cancelled` or `expired`, or raises `TimeoutError`. A request the AI couldn't scope
stays `submitted`. API errors raise `WeirkeyError` with the HTTP `status_code`.
