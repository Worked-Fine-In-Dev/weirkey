from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from weirkey_server.auth import TOKEN_PREFIX, token_for
from weirkey_server.backstage import BackstageAuth
from weirkey_server.config import Settings
from weirkey_server.execution import Executor
from weirkey_server.intake import Proposer
from weirkey_server.models import Actor, ApiToken
from weirkey_server.oidc import DiscoveryUnavailable, OidcAuth, WorkloadOidcAuth
from weirkey_server.policy import PolicyEngine
from weirkey_server.slack import Notifier, SlackClient

_bearer = HTTPBearer(auto_error=False)


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_policy(request: Request) -> PolicyEngine:
    policy: PolicyEngine = request.app.state.policy
    return policy


def get_proposer(request: Request) -> Proposer:
    proposer: Proposer = request.app.state.proposer
    return proposer


def get_notifier(request: Request) -> Notifier | None:
    notifier: Notifier | None = request.app.state.notifier
    return notifier


def get_executors(request: Request) -> dict[str, Executor]:
    executors: dict[str, Executor] = request.app.state.executors
    return executors


def get_slack(request: Request) -> SlackClient:
    client: SlackClient = request.app.state.slack
    return client


SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
PolicyDep = Annotated[PolicyEngine, Depends(get_policy)]
ProposerDep = Annotated[Proposer, Depends(get_proposer)]
NotifierDep = Annotated[Notifier | None, Depends(get_notifier)]
SlackDep = Annotated[SlackClient, Depends(get_slack)]
ExecutorsDep = Annotated[dict[str, Executor], Depends(get_executors)]


def current_token(
    session: SessionDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> ApiToken:
    token = token_for(session, creds.credentials) if creds else None
    if token is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "missing or invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token


TokenDep = Annotated[ApiToken, Depends(current_token)]


@dataclass(frozen=True)
class Caller:
    actor: Actor
    token: ApiToken | None  # None when signed in with a Backstage or OIDC token
    via_backstage: bool = False

    @property
    def sign_in(self) -> str | None:
        """The sign-in this call came through, directly or with a token minted through one."""
        return self.actor.external_id if self.token is None else self.token.issued_via_external_id


def api_path(request: Request) -> str:
    """The request path below the app's root path, as a Backstage assertion names it."""
    path: str = request.scope["path"]
    root: str = request.scope.get("root_path", "")
    return path[len(root) :] if root and path.startswith(root) else path


def current_caller(
    request: Request,
    session: SessionDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Caller:
    if creds:
        cred = creds.credentials
        backstage: BackstageAuth | None = request.app.state.backstage
        oidc: OidcAuth | None = request.app.state.oidc
        workload_oidc: WorkloadOidcAuth | None = request.app.state.workload_oidc
        # Verified before the first query: on SQLite that query takes the write lock, which
        # would otherwise be held while signing keys are fetched.
        ref = sub = None
        workload: tuple[str, str] | None = None
        oidc_unavailable = False
        workload_unavailable = False
        if not cred.startswith(TOKEN_PREFIX):
            if backstage is not None:
                ref = backstage.user_ref(cred, request.method, api_path(request))
            if ref is None and workload_oidc is not None:
                try:
                    workload = workload_oidc.verify(cred)
                except DiscoveryUnavailable:
                    if oidc is None:
                        raise HTTPException(
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                            "can't reach the workload identity provider; try again shortly",
                            headers={"Retry-After": "30"},
                        ) from None
                    workload_unavailable = True
            same_issuer = (
                oidc is not None
                and workload is not None
                and workload_oidc is not None
                and workload_oidc.issuer_for(workload[0]) == oidc.issuer
            )
            if ref is None and oidc is not None and (workload is None or same_issuer):
                try:
                    sub = oidc.subject(cred)
                except DiscoveryUnavailable:
                    if workload is None:
                        raise HTTPException(
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                            "can't reach the identity provider; try again shortly",
                            headers={"Retry-After": "30"},
                        ) from None
                    oidc_unavailable = True
        if backstage is not None and ref is not None:
            actor = backstage.actor_for(session, ref)
            if actor is not None:
                return Caller(actor, None, via_backstage=True)
        if workload_oidc is not None and workload is not None:
            actor = workload_oidc.actor_for(session, workload[0], workload[1])
            if actor is not None:
                return Caller(actor, None)
        if oidc_unavailable:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "can't reach the identity provider; try again shortly",
                headers={"Retry-After": "30"},
            )
        if oidc is not None and sub is not None:
            if workload_unavailable and workload_oidc is not None:
                provider = workload_oidc.provider_for_issuer(oidc.issuer)
                jwt_sub = workload_oidc.unverified_subject(cred)
                if (
                    provider is not None
                    and jwt_sub is not None
                    and workload_oidc.actor_for(session, provider, jwt_sub) is not None
                ):
                    raise HTTPException(
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                        "can't reach the workload identity provider; try again shortly",
                        headers={"Retry-After": "30"},
                    )
            actor = oidc.actor_for(session, sub)
            if actor is not None:
                return Caller(actor, None)
        if workload_unavailable:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "can't reach the workload identity provider; try again shortly",
                headers={"Retry-After": "30"},
            )
        if ref is None and workload is None and sub is None:
            token = token_for(session, cred)
            if token is not None:
                return Caller(token.actor, token)
    raise HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "missing or invalid token",
        headers={"WWW-Authenticate": "Bearer"},
    )


CallerDep = Annotated[Caller, Depends(current_caller)]


def deciding_caller(caller: CallerDep) -> Caller:
    """A caller who may change a request that was already asked: decide, re-scope, run, cancel
    or collect it.

    Not a Backstage sign-in: the backend plugin signs an assertion for whoever presents the
    user's Backstage token, and Backstage forwards that token to every proxy endpoint with
    `credentials: forward` and to other backend plugins. A Backstage sign-in views and asks.
    """
    if caller.via_backstage:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "a Backstage sign-in can only view and ask for access; approve, deny, run or cancel "
            "in the Weirkey web UI, Slack or the CLI",
        )
    return caller


DecidingCallerDep = Annotated[Caller, Depends(deciding_caller)]


def current_actor(caller: CallerDep) -> Actor:
    return caller.actor


ActorDep = Annotated[Actor, Depends(current_actor)]


def admin_actor(actor: ActorDep) -> Actor:
    if not actor.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin only")
    return actor


AdminDep = Annotated[Actor, Depends(admin_actor)]


def admin_caller(caller: CallerDep) -> Caller:
    admin_actor(caller.actor)
    return caller


AdminCallerDep = Annotated[Caller, Depends(admin_caller)]
