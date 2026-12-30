"""`weirkey` command line, built on `weirkey.Client`."""

import contextlib
import json
import os
import signal
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, NoReturn

import httpx
import typer

from weirkey import login as signin
from weirkey.client import (
    DEFAULT_URL,
    UNSET,
    Client,
    Unset,
    WeirkeyError,
    new_token,
    scope_differs,
)
from weirkey.client import scope as make_scope
from weirkey.terraform_step import app as terraform_app

app = typer.Typer(help="Ask for infrastructure access, approve requests, and read evidence.")
systems_app = typer.Typer(help="Target systems.")
actors_app = typer.Typer(help="People and agents (admin).")
app.add_typer(systems_app, name="systems")
app.add_typer(actors_app, name="actors")
token_app = typer.Typer(help="Your API token.")
app.add_typer(token_app, name="token")
app.add_typer(terraform_app, name="terraform")

JsonOpt = Annotated[bool, typer.Option("--json", help="Print the raw JSON response.")]


def duration_text(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds} s"


def make_client() -> Client:
    if os.environ.get("WEIRKEY_TOKEN") or os.environ.get("WEIRKEY_TOKEN_SECRET"):
        return Client()
    url = os.environ.get("WEIRKEY_API_URL", DEFAULT_URL)
    if signin.saved_token(url) is None:
        raise WeirkeyError(
            "set WEIRKEY_TOKEN to your Weirkey API token (or WEIRKEY_TOKEN_SECRET to the cloud "
            "secret that holds it), or run `weirkey login`"
        )
    # Looked up for each call, so a long `weirkey gate` wait refreshes an expiring sign-in.
    return Client(url, lambda: signin.saved_token(url) or "")


def _fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(1)


def _api[T](call: Callable[[Client], T]) -> T:
    try:
        with make_client() as client:
            return call(client)
    except WeirkeyError as exc:
        _fail(str(exc))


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
    return make_scope(action, resources, duration, parsed)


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
    me = _api(lambda c: c.whoami())
    if as_json:
        _print_json(me)
    else:
        roles = "".join(f", {role}" for role in ("admin", "approver") if me.get(f"is_{role}"))
        typer.echo(f"{me['name']} ({me['kind']}{roles})  {me['id']}")


@app.command()
def login(
    client_secret: Annotated[
        str | None,
        typer.Option(
            envvar="WEIRKEY_OIDC_CLIENT_SECRET",
            help="Only for providers whose device sign-in needs one, such as Google.",
        ),
    ] = None,
) -> None:
    """Sign in with your company's identity provider instead of using an API token."""
    url = os.environ.get("WEIRKEY_API_URL", DEFAULT_URL)
    try:
        with httpx.Client(timeout=30) as http:
            saved = signin.device_login(
                url, http=http, show=typer.echo, client_secret=client_secret
            )
        with Client(url, saved["id_token"]) as client:
            me = client.whoami()
    except httpx.HTTPError as exc:
        _fail(f"sign-in failed: {exc}")
    except WeirkeyError as exc:
        if exc.status_code != 401:
            _fail(str(exc))
        value = signin.claims(saved["id_token"]).get(saved["user_claim"])
        _fail(
            "you signed in, but no Weirkey actor is linked to you. Ask an admin to run: "
            f"weirkey actors update <your actor id> --external-id oidc:{value}"
        )
    signin.save(saved)
    typer.echo(f"signed in as {me['name']}")
    for var in ("WEIRKEY_TOKEN", "WEIRKEY_TOKEN_SECRET"):
        if os.environ.get(var):
            typer.echo(f"note: {var} is set and is used instead; unset it to use this sign-in")
            break


@app.command()
def logout() -> None:
    """Forget the sign-in saved by `weirkey login`."""
    typer.echo("signed out" if signin.logout() else "not signed in")


def _explicit_scope(
    system: str | None,
    action: str | None,
    resource: list[str] | None,
    duration: int | None,
    param: list[str] | None,
) -> dict[str, Any] | None:
    if action is None:
        if resource or param or duration is not None:
            _fail("--resource, --duration and --param need --action")
        return None
    if system is None or not resource:
        _fail("--action needs --system and at least one --resource")
    seconds = 3600 if duration is None else duration
    return _scope(action, resource, seconds, param or [])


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
    explicit = _explicit_scope(system, action, resource, duration, param)
    req = _api(
        lambda c: c.request(text, system=system, scope=explicit, justification=justification)
    )
    _show(req, as_json)


def _raise_interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


@contextmanager
def _interrupt_on_sigterm() -> Iterator[None]:
    """CI runners stop a cancelled job with SIGTERM; treat it like Ctrl-C so cleanup runs."""
    if threading.current_thread() is not threading.main_thread():  # e.g. a Prefect task
        yield
        return
    previous = signal.signal(signal.SIGTERM, _raise_interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def _signals_held() -> Iterator[list[int]]:
    """Hold Ctrl-C and SIGTERM until the block ends, so a request is never created unseen."""
    caught: list[int] = []
    if threading.current_thread() is not threading.main_thread():  # only it may set handlers
        yield caught
        return

    def hold(signum: int, frame: object) -> None:
        caught.append(signum)

    previous = {s: signal.signal(s, hold) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield caught
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)


def _cancel_interrupted(client: Client, request_id: str) -> NoReturn:
    client.cancel(request_id)
    typer.echo(f"error: interrupted; cancelled request {request_id}", err=True)
    raise typer.Exit(130)


def _await_decision(client: Client, req: dict[str, Any], timeout: float) -> dict[str, Any]:
    if req["status"] == "submitted":
        client.cancel(req["id"])
        _fail(
            f"Weirkey could not scope request {req['id']}, so it was cancelled; "
            "give --system, --action and --resource"
        )
    try:
        with _interrupt_on_sigterm():
            return client.wait(req["id"], timeout=timeout, current=req)
    # Nobody is waiting any more, so a late approval must not grant access.
    except KeyboardInterrupt:
        _cancel_interrupted(client, req["id"])
    except TimeoutError:
        cancelled = client.cancel(req["id"])
        typer.echo(
            f"error: no decision within {timeout:g} s; cancelled request {req['id']}", err=True
        )
        return cancelled
    # e.g. Dagster or Prefect stopping the step, or the server failing mid-wait.
    except BaseException:
        with contextlib.suppress(Exception):
            client.cancel(req["id"])
        raise


def _check_scope(
    client: Client, req: dict[str, Any], system: str | None, explicit: dict[str, Any]
) -> None:
    if scope_differs(req, system, explicit):
        client.cancel(req["id"])
        _fail(f"the approved scope differs from the one asked for; cancelled request {req['id']}")


def run_gate(
    text: str,
    *,
    system: str | None,
    justification: str | None,
    action: str | None,
    resource: list[str] | None,
    duration: int | None,
    param: list[str] | None,
    timeout: float,
    execute: bool,
) -> dict[str, Any]:
    """`weirkey gate` without printing the result; raises typer.Exit on errors it reported."""
    if timeout < 0:
        _fail("--timeout must be 0 or more")
    explicit = _explicit_scope(system, action, resource, duration, param)
    if explicit is None and not execute:
        # The pipeline makes the change itself, so the approval must name that change: a scope
        # proposed from the text could be a different one that policy allows.
        _fail("without --execute, gate needs --system, --action and --resource")
    try:
        with make_client() as client:
            with _signals_held() as caught:
                req = client.request(
                    text, system=system, scope=explicit, justification=justification
                )
            if caught:
                _cancel_interrupted(client, req["id"])
            req = _await_decision(client, req, timeout)
            if req["status"] == "approved" and explicit is not None:
                _check_scope(client, req, system, explicit)
            if execute and req["status"] == "approved":
                req = client.execute(req["id"])
    except WeirkeyError as exc:
        _fail(str(exc))
    return req


@app.command()
def gate(
    text: Annotated[str, typer.Argument(help="What the pipeline is about to do.")],
    system: Annotated[str | None, typer.Option(help="Target system id.")] = None,
    justification: Annotated[str | None, typer.Option(help="Why, e.g. a link to the run.")] = None,
    action: ActionOpt = None,
    resource: ResourceOpt = None,
    duration: Annotated[int | None, typer.Option(help="Seconds [default: 3600].")] = None,
    param: ParamOpt = None,
    timeout: Annotated[
        float, typer.Option(min=0, help="Seconds to wait for a decision before cancelling.")
    ] = 3600,
    execute: Annotated[
        bool, typer.Option("--execute", help="Have Weirkey make the approved change too.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Submit a request and wait; exit 0 only if it is approved (or done, with --execute).

    For CI pipelines. Without --execute, give --system, --action and --resource for the change
    the pipeline makes; the gate fails if the approved scope differs. A request still undecided
    after --timeout, or when the job is cancelled, is cancelled too.
    """
    req = run_gate(
        text,
        system=system,
        justification=justification,
        action=action,
        resource=resource,
        duration=duration,
        param=param,
        timeout=timeout,
        execute=execute,
    )
    _show(req, as_json)
    if req["status"] != ("completed" if execute else "approved"):
        raise typer.Exit(1)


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
    explicit = _scope(action, resource, duration, param or [])
    _show(_api(lambda c: c.set_scope(request_id, system, explicit)), as_json)


@app.command("list")
def list_requests(
    status: Annotated[str | None, typer.Option(help="Only this status.")] = None,
    limit: Annotated[int, typer.Option(min=1, max=500)] = 20,
    as_json: JsonOpt = False,
) -> None:
    """List recent requests."""
    reqs = _api(lambda c: c.list_requests(status, limit))
    if as_json:
        _print_json(reqs)
        return
    for r in reqs:
        what = r["scope"]["action"] if r.get("scope") else (r.get("raw_text") or "")
        typer.echo(f"{r['id']}  {r['status']:<16}  {_safe(what)}")


@app.command()
def show(request_id: str, as_json: JsonOpt = False) -> None:
    """Show one request with its proposal, policy decision, and approvals."""
    _show(_api(lambda c: c.get(request_id)), as_json)


CommentOpt = Annotated[str | None, typer.Option(help="Note recorded with your decision.")]


@app.command()
def approve(request_id: str, comment: CommentOpt = None, as_json: JsonOpt = False) -> None:
    """Approve a request that is pending approval."""
    _show(_api(lambda c: c.approve(request_id, comment)), as_json)


@app.command()
def deny(request_id: str, comment: CommentOpt = None, as_json: JsonOpt = False) -> None:
    """Deny a request that is pending approval."""
    _show(_api(lambda c: c.deny(request_id, comment)), as_json)


@app.command()
def cancel(request_id: str, as_json: JsonOpt = False) -> None:
    """Cancel your request."""
    _show(_api(lambda c: c.cancel(request_id)), as_json)


@app.command()
def execute(request_id: str, as_json: JsonOpt = False) -> None:
    """Have Weirkey make your approved change (restart, scale) itself."""
    _show(_api(lambda c: c.execute(request_id)), as_json)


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
        _print_json(_api(lambda c: c.credentials(request_id)))
        return
    # Create a private temp file before collecting, since the credential can be collected only
    # once, then rename it into place: a symlink at the path is replaced, never followed.
    name = f"weirkey-{request_id[:8]}.kubeconfig"
    path = out or Path(name)
    if path.is_dir():
        path = path / name
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    except OSError as exc:
        _fail(f"cannot write {path}: {exc.strerror}")
    try:
        with os.fdopen(fd, "w") as f:
            issued = _api(lambda c: c.credentials(request_id))
            f.write(issued["kubeconfig"])
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    typer.echo(f"wrote {path} (valid until {issued['expires_at']})")
    if resources := issued.get("resources"):
        typer.echo(f"can read: {', '.join(resources)}")
    typer.echo(f"export KUBECONFIG={path}")
    if resources:
        typer.echo(f"kubectl logs {resources[0]}")


@app.command()
def mcp() -> None:
    """Run the MCP server on stdio so AI agents can request access (needs weirkey\\[mcp])."""
    try:
        from weirkey.mcp_server import main as serve
    except ModuleNotFoundError as exc:
        if exc.name != "mcp" and not (exc.name or "").startswith("mcp."):
            raise
        _fail("the MCP server needs the mcp extra: pip install 'weirkey[mcp]'")
    serve()


@app.command()
def evidence(
    request_id: Annotated[str | None, typer.Option("--request", help="Only this request.")] = None,
    after_seq: Annotated[int, typer.Option(min=0, help="Start after this seq (paging).")] = 0,
    limit: Annotated[int, typer.Option(min=1, max=1000)] = 200,
    as_json: JsonOpt = False,
) -> None:
    """Read the evidence log (all of it needs admin). Page with --after-seq <last seq shown>."""
    events = _api(lambda c: c.evidence(request_id, after_seq, limit))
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
    result = _api(lambda c: c.verify())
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
    systems = _api(lambda c: c.systems())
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
    settings = None
    if config is not None:
        try:
            settings = json.loads(config)
        except json.JSONDecodeError as exc:
            _fail(f"--config is not valid JSON: {exc}")
        if not isinstance(settings, dict):
            _fail("--config must be a JSON object")
    system = _api(lambda c: c.add_system(name, kind, environment, settings))
    _print_json(system) if as_json else typer.echo(system["id"])


@actors_app.command("list")
def actors_list(as_json: JsonOpt = False) -> None:
    """List actors."""
    actors = _api(lambda c: c.actors())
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
    owner: Annotated[
        str | None,
        typer.Option(
            help="Human owner id (omit for org-owned service agents like Datadog or CI bots)."
        ),
    ] = None,
    external_id: Annotated[
        str | None, typer.Option(help="Identity elsewhere, e.g. slack:U0123ABCD.")
    ] = None,
    admin: Annotated[bool, typer.Option(help="Make this human an admin.")] = False,
    approver: Annotated[
        bool, typer.Option(help="Let this human approve other people's requests.")
    ] = False,
    token_sha256: Annotated[
        str | None,
        typer.Option(
            "--token-sha256",
            help="Enroll the token this human made with `weirkey token new`, by its SHA-256, "
            "instead of printing a new one. Off unless the server allows enrolled tokens.",
        ),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Create an actor and print its API token (admin)."""
    if kind not in ("human", "agent"):
        _fail("--kind must be human or agent")
    actor = _api(
        lambda c: c.add_actor(
            name,
            kind,  # type: ignore[arg-type]
            owner=owner,
            external_id=external_id,
            admin=admin,
            approver=approver,
            token_sha256=token_sha256,
        )
    )
    if as_json:
        _print_json(actor)
    elif actor["token"] is None:
        typer.echo(f"id:    {actor['id']}\ntoken: enrolled; only its maker has it")
    else:
        typer.echo(f"id:    {actor['id']}\ntoken: {actor['token']}")


@actors_app.command("update")
def actors_update(
    actor_id: str,
    external_id: Annotated[
        str | None, typer.Option(help="Link an identity elsewhere, e.g. slack:U0123ABCD.")
    ] = None,
    owner: Annotated[
        str | None, typer.Option(help="Transfer an agent's ownership to this human actor id.")
    ] = None,
    clear_owner: Annotated[
        bool, typer.Option("--clear-owner", help="Make an agent org-owned (no single human owner).")
    ] = False,
    approver: Annotated[
        bool | None, typer.Option("--approver/--no-approver", help="Grant or remove approval.")
    ] = None,
    disable: Annotated[
        bool | None,
        typer.Option("--disable/--enable", help="Disabling also revokes every token."),
    ] = None,
    unlink: Annotated[bool, typer.Option(help="Remove the linked identity.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Change an existing actor (admin)."""
    if unlink and external_id is not None:
        _fail("use either --external-id or --unlink")
    if clear_owner and owner is not None:
        _fail("use either --owner or --clear-owner")
    if owner is not None and not owner:
        _fail("--owner cannot be empty; use --clear-owner to remove the owner")
    link: str | None | Unset = None if unlink else (external_id or UNSET)
    new_owner: str | None | Unset = None if clear_owner else (UNSET if owner is None else owner)
    actor = _api(
        lambda c: c.update_actor(
            actor_id, external_id=link, owner=new_owner, approver=approver, disabled=disable
        )
    )
    if as_json:
        _print_json(actor)
    else:
        state = "disabled" if actor.get("disabled") else "active"
        typer.echo(f"{actor['id']} {_safe(actor['name'])} ({state})")


@actors_app.command("revoke-tokens")
def actors_revoke_tokens(actor_id: str) -> None:
    """Revoke every API token an actor holds (admin)."""
    typer.echo(f"revoked {_api(lambda c: c.revoke_tokens(actor_id))} token(s)")


@actors_app.command("tokens")
def actors_tokens(actor_id: str, as_json: JsonOpt = False) -> None:
    """List an actor's API tokens with expiry and last use (admin)."""
    _print_tokens(_api(lambda c: c.tokens(actor_id)), as_json)


ExpiresOpt = Annotated[
    int | None, typer.Option(help="Days until the new token expires; defaults to the server's.")
]


@actors_app.command("issue-token")
def actors_issue_token(actor_id: str, expires_in_days: ExpiresOpt = None) -> None:
    """Issue another API token for an actor and print it (admin)."""
    typer.echo(_api(lambda c: c.issue_token(actor_id, expires_in_days=expires_in_days))["token"])


@token_app.command("rotate")
def token_rotate(expires_in_days: ExpiresOpt = None) -> None:
    """Revoke all your tokens and print a new one that only you have seen."""
    typer.echo(_api(lambda c: c.rotate_token(expires_in_days=expires_in_days)))


@token_app.command("new")
def token_new() -> None:
    """Make a token on this machine for an admin to enroll: print it and its SHA-256.

    Keep the token; give only the SHA-256 to the admin who runs
    `weirkey actors add NAME --token-sha256 SHA256`. Nothing is sent to the server.
    """
    token, digest = new_token()
    typer.echo(f"token:  {token}\nsha256: {digest}")


@token_app.command("list")
def token_list(as_json: JsonOpt = False) -> None:
    """List your API tokens with expiry and last use."""
    _print_tokens(_api(lambda c: c.tokens()), as_json)


def _print_tokens(tokens: list[dict[str, Any]], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(tokens, indent=2))
        return
    for t in tokens:
        state = "revoked" if t["revoked"] else f"expires {t['expires_at'] or 'never'}"
        last_used = t["last_used_at"] or "never"
        typer.echo(f"{t['id']} created {t['created_at']} {state} last used {last_used}")


def main() -> None:
    app()
