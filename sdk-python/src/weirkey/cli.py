"""`weirkey` command line: a thin client over the HTTP API for people and agents."""

import json
import os
from pathlib import Path
from typing import Annotated, Any, NoReturn

import httpx
import typer

app = typer.Typer(help="Ask for infrastructure access, approve requests, and read evidence.")
systems_app = typer.Typer(help="Target systems.")
actors_app = typer.Typer(help="People and agents (admin).")
app.add_typer(systems_app, name="systems")
app.add_typer(actors_app, name="actors")
token_app = typer.Typer(help="Your API token.")
app.add_typer(token_app, name="token")

JsonOpt = Annotated[bool, typer.Option("--json", help="Print the raw JSON response.")]


def duration_text(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds} s"


def make_client() -> httpx.Client:
    url = os.environ.get("WEIRKEY_API_URL", "http://localhost:8000")
    token = os.environ.get("WEIRKEY_TOKEN")
    if not token:
        _fail("set WEIRKEY_TOKEN to your Weirkey API token")
    return httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=60)


def _fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(1)


def _call(method: str, path: str, **kwargs: Any) -> Any:
    try:
        with make_client() as client:
            resp = client.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        _fail(f"could not reach Weirkey: {exc}")
    if resp.is_error:
        try:
            detail = resp.json().get("detail", resp.text)
        except ValueError:
            detail = resp.text
        _fail(f"{resp.status_code}: {detail if isinstance(detail, str) else json.dumps(detail)}")
    return resp.json()


def _print_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2))


def _scope(action: str, resources: list[str], duration: int, params: list[str]) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for p in params:
        key, sep, value = p.partition("=")
        if not sep or not key:
            _fail(f"--param must look like key=value, got {p!r}")
        try:
            parsed[key] = json.loads(value)
        except ValueError:
            parsed[key] = value
    return {
        "action": action,
        "resources": resources,
        "duration_seconds": duration,
        "params": parsed,
    }


def _safe(value: Any) -> str:
    """Show control characters as escapes so stored text can't rewrite the terminal."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(value))


def _print_request(req: dict[str, Any]) -> None:
    typer.echo(f"{req['id']}  {req['status']}")
    if req.get("raw_text"):
        typer.echo(f"  text:     {_safe(req['raw_text'])}")
    if scope := req.get("scope"):
        typer.echo(f"  system:   {req['system_id']}")
        resources = ", ".join(scope["resources"])
        typer.echo(f"  action:   {_safe(scope['action'])} on {_safe(resources)}")
        typer.echo(f"  duration: {duration_text(scope['duration_seconds'])}")
        if scope.get("params"):
            typer.echo(f"  params:   {json.dumps(scope['params'])}")
    if req.get("proposals"):
        p = req["proposals"][-1]
        typer.echo(f"  proposed: by {_safe(p['model'])}: {_safe(p['rationale'])}")
    if req.get("decisions"):
        d = req["decisions"][-1]
        typer.echo(f"  policy:   {d['outcome']}: {_safe('; '.join(d['reasons']))}")
    for a in req.get("approvals", []):
        comment = f": {_safe(a['comment'])}" if a.get("comment") else ""
        typer.echo(f"  {a['verdict']}:  by {a['approver_id']}{comment}")
    if req.get("expires_at"):
        typer.echo(f"  expires:  {req['expires_at']}")
    if (ex := req.get("execution")) and ex.get("service_account"):
        typer.echo(f"  access:   {_safe(ex['namespace'])}/{_safe(ex['service_account'])}")
    if (ex := req.get("execution")) and (result := ex.get("result")):
        for name, change in (result.get("deployments") or {}).items():
            where = f"{_safe(result.get('namespace'))}/{_safe(name)}"
            typer.echo(f"  done:     {where}: {_safe(change)}")


def _show(req: dict[str, Any], as_json: bool) -> None:
    _print_json(req) if as_json else _print_request(req)


ActionOpt = Annotated[
    str | None, typer.Option(help="Scoped action, e.g. kubernetes.rollout_restart.")
]
ResourceOpt = Annotated[list[str] | None, typer.Option("--resource", help="Resource, repeatable.")]
DurationOpt = Annotated[int, typer.Option(help="Duration in seconds.")]
ParamOpt = Annotated[
    list[str] | None, typer.Option("--param", help="key=value scope parameter, repeatable.")
]


@app.command()
def whoami(as_json: JsonOpt = False) -> None:
    """Show the actor your token belongs to."""
    me = _call("GET", "/v1/actors/me")
    if as_json:
        _print_json(me)
    else:
        roles = "".join(f", {role}" for role in ("admin", "approver") if me.get(f"is_{role}"))
        typer.echo(f"{me['name']} ({me['kind']}{roles})  {me['id']}")


@app.command()
def ask(
    text: Annotated[str, typer.Argument(help="What you need, in plain language.")],
    system: Annotated[str | None, typer.Option(help="Target system id.")] = None,
    justification: Annotated[str | None, typer.Option(help="Why you need it.")] = None,
    action: ActionOpt = None,
    resource: ResourceOpt = None,
    duration: Annotated[int | None, typer.Option(help="Seconds [default: 3600].")] = None,
    param: ParamOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Submit a request. Without --action, Weirkey proposes the scope from the text."""
    body: dict[str, Any] = {"text": text, "justification": justification, "system_id": system}
    if action is None:
        if resource or param or duration is not None:
            _fail("--resource, --duration and --param need --action")
    else:
        if system is None or not resource:
            _fail("--action needs --system and at least one --resource")
        seconds = 3600 if duration is None else duration
        body["scope"] = _scope(action, resource, seconds, param or [])
    _show(_call("POST", "/v1/requests", json=body), as_json)


@app.command()
def scope(
    request_id: str,
    system: Annotated[str, typer.Option(help="Target system id.")],
    action: Annotated[str, typer.Option(help="Scoped action, e.g. kubernetes.rollout_restart.")],
    resource: Annotated[list[str], typer.Option("--resource", help="Resource, repeatable.")],
    duration: DurationOpt = 3600,
    param: ParamOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Set the scope on a request Weirkey could not scope by itself."""
    body = {"system_id": system, "scope": _scope(action, resource, duration, param or [])}
    _show(_call("POST", f"/v1/requests/{request_id}/scope", json=body), as_json)


@app.command("list")
def list_requests(
    status: Annotated[str | None, typer.Option(help="Only this status.")] = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 20,
    as_json: JsonOpt = False,
) -> None:
    """List recent requests."""
    params: dict[str, Any] = {"limit": limit}
    if status:
        params["status"] = status
    reqs = _call("GET", "/v1/requests", params=params)
    if as_json:
        _print_json(reqs)
        return
    for r in reqs:
        what = r["scope"]["action"] if r.get("scope") else (r.get("raw_text") or "")
        typer.echo(f"{r['id']}  {r['status']:<16}  {_safe(what)}")


@app.command()
def show(request_id: str, as_json: JsonOpt = False) -> None:
    """Show one request with its proposal, policy decision, and approvals."""
    _show(_call("GET", f"/v1/requests/{request_id}"), as_json)


CommentOpt = Annotated[str | None, typer.Option(help="Note recorded with your decision.")]


@app.command()
def approve(request_id: str, comment: CommentOpt = None, as_json: JsonOpt = False) -> None:
    """Approve a request that is pending approval."""
    body = {"verdict": "approve", "comment": comment}
    _show(_call("POST", f"/v1/requests/{request_id}/approvals", json=body), as_json)


@app.command()
def deny(request_id: str, comment: CommentOpt = None, as_json: JsonOpt = False) -> None:
    """Deny a request that is pending approval."""
    body = {"verdict": "deny", "comment": comment}
    _show(_call("POST", f"/v1/requests/{request_id}/approvals", json=body), as_json)


@app.command()
def cancel(request_id: str, as_json: JsonOpt = False) -> None:
    """Cancel your request."""
    _show(_call("POST", f"/v1/requests/{request_id}/cancel"), as_json)


@app.command()
def execute(request_id: str, as_json: JsonOpt = False) -> None:
    """Have Weirkey make your approved change (restart, scale) itself."""
    _show(_call("POST", f"/v1/requests/{request_id}/execute"), as_json)


@app.command()
def credentials(
    request_id: str,
    out: Annotated[
        Path | None, typer.Option("--out", "-o", help="Kubeconfig path [weirkey-<id>.kubeconfig].")
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Collect the short-lived credential for your approved request. It is shown only once."""
    if as_json:
        _print_json(_call("POST", f"/v1/requests/{request_id}/credentials"))
        return
    # Open the file before collecting: the credential can be collected only once.
    path = out or Path(f"weirkey-{request_id[:8]}.kubeconfig")
    existed = path.exists()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        else:  # Windows before Python 3.13
            os.chmod(path, 0o600)
    except OSError as exc:
        _fail(f"cannot write {path}: {exc.strerror}")
    with os.fdopen(fd, "w") as f:
        try:
            issued = _call("POST", f"/v1/requests/{request_id}/credentials")
        except BaseException:
            f.close()  # Windows can't delete an open file
            if not existed:
                path.unlink(missing_ok=True)
            raise
        f.write(issued["kubeconfig"])
        f.truncate()
    typer.echo(f"wrote {path} (valid until {issued['expires_at']})")
    typer.echo(f"export KUBECONFIG={path}")


@app.command()
def evidence(
    request_id: Annotated[str | None, typer.Option("--request", help="Only this request.")] = None,
    after_seq: Annotated[int, typer.Option(min=0, help="Start after this seq (paging).")] = 0,
    limit: Annotated[int, typer.Option(min=1, max=1000)] = 200,
    as_json: JsonOpt = False,
) -> None:
    """Read the evidence log (all of it needs admin). Page with --after-seq <last seq shown>."""
    params: dict[str, Any] = {"after_seq": after_seq, "limit": limit}
    if request_id:
        params["request_id"] = request_id
    events = _call("GET", "/v1/evidence", params=params)
    if as_json:
        _print_json(events)
        return
    for e in events:
        typer.echo(
            f"{e['seq']:>6}  {e['created_at']}  {e['event_type']:<24}  {e['actor_id'] or '-'}"
        )


@app.command()
def verify(as_json: JsonOpt = False) -> None:
    """Verify the evidence hash chain (admin)."""
    result = _call("GET", "/v1/evidence/verify")
    if as_json:
        _print_json(result)
        if not result["valid"]:
            raise typer.Exit(1)
    elif result["valid"]:
        typer.echo(f"valid: {result['events_checked']} events checked")
    else:
        _fail(f"chain broken at seq {result['first_invalid_seq']}: {result['error']}")


@systems_app.command("list")
def systems_list(as_json: JsonOpt = False) -> None:
    """List target systems."""
    systems = _call("GET", "/v1/systems")
    if as_json:
        _print_json(systems)
        return
    for s in systems:
        typer.echo(f"{s['id']}  {_safe(s['name'])}  {_safe(s['kind'])}  {_safe(s['environment'])}")


@systems_app.command("add")
def systems_add(
    name: str,
    kind: Annotated[str, typer.Option(help="e.g. kubernetes, terraform.")],
    environment: Annotated[str, typer.Option(help="e.g. staging, production.")],
    config: Annotated[
        str | None,
        typer.Option(help='Executor settings as JSON, e.g. \'{"context": "kind-weirkey"}\'.'),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Register a target system (admin)."""
    body: dict[str, Any] = {"name": name, "kind": kind, "environment": environment}
    if config is not None:
        try:
            body["config"] = json.loads(config)
        except json.JSONDecodeError as exc:
            _fail(f"--config is not valid JSON: {exc}")
        if not isinstance(body["config"], dict):
            _fail("--config must be a JSON object")
    system = _call("POST", "/v1/systems", json=body)
    _print_json(system) if as_json else typer.echo(system["id"])


@actors_app.command("list")
def actors_list(as_json: JsonOpt = False) -> None:
    """List actors."""
    actors = _call("GET", "/v1/actors")
    if as_json:
        _print_json(actors)
        return
    for a in actors:
        ext = _safe(a["external_id"] or "")
        typer.echo(f"{a['id']}  {a['kind']:<5}  {_safe(a['name'])}  {ext}")


@actors_app.command("add")
def actors_add(
    name: str,
    kind: Annotated[str, typer.Option(help="human or agent.")] = "human",
    owner: Annotated[str | None, typer.Option(help="Owner id, required for agents.")] = None,
    external_id: Annotated[
        str | None, typer.Option(help="Identity elsewhere, e.g. slack:U0123ABCD.")
    ] = None,
    admin: Annotated[bool, typer.Option(help="Make this human an admin.")] = False,
    approver: Annotated[
        bool, typer.Option(help="Let this human approve other people's requests.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Create an actor and print its API token (admin)."""
    body = {
        "name": name,
        "kind": kind,
        "owner_id": owner,
        "external_id": external_id,
        "is_admin": admin,
        "is_approver": approver,
    }
    actor = _call("POST", "/v1/actors", json=body)
    if as_json:
        _print_json(actor)
    else:
        typer.echo(f"id:    {actor['id']}\ntoken: {actor['token']}")


@actors_app.command("update")
def actors_update(
    actor_id: str,
    external_id: Annotated[
        str | None, typer.Option(help="Link an identity elsewhere, e.g. slack:U0123ABCD.")
    ] = None,
    approver: Annotated[
        bool | None, typer.Option("--approver/--no-approver", help="Grant or remove approval.")
    ] = None,
    disable: Annotated[
        bool | None,
        typer.Option("--disable/--enable", help="Disabling also revokes every token."),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Change an existing actor (admin)."""
    body = {"external_id": external_id, "is_approver": approver, "disabled": disable}
    actor = _call(
        "PATCH", f"/v1/actors/{actor_id}", json={k: v for k, v in body.items() if v is not None}
    )
    if as_json:
        _print_json(actor)
    else:
        state = "disabled" if actor.get("disabled") else "active"
        typer.echo(f"{actor['id']} {_safe(actor['name'])} ({state})")


@actors_app.command("revoke-tokens")
def actors_revoke_tokens(actor_id: str) -> None:
    """Revoke every API token an actor holds (admin)."""
    result = _call("DELETE", f"/v1/actors/{actor_id}/tokens")
    typer.echo(f"revoked {result['revoked']} token(s)")


@token_app.command("rotate")
def token_rotate() -> None:
    """Revoke all your tokens and print a new one that only you have seen."""
    result = _call("POST", "/v1/actors/me/tokens")
    typer.echo(result["token"])


def main() -> None:
    app()
