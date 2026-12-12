# Python SDK

`pip install weirkey` gives agents and scripts a client with only `httpx` as a dependency
(plus `typer` for the CLI). It reads `WEIRKEY_API_URL` and `WEIRKEY_TOKEN` like the CLI.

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
