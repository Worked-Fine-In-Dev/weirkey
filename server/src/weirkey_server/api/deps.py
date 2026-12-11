from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from weirkey_server.auth import token_for
from weirkey_server.config import Settings
from weirkey_server.execution import Executor
from weirkey_server.intake import Proposer
from weirkey_server.models import Actor, ApiToken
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


def current_actor(token: TokenDep) -> Actor:
    return token.actor


ActorDep = Annotated[Actor, Depends(current_actor)]


def admin_actor(actor: ActorDep) -> Actor:
    if not actor.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin only")
    return actor


AdminDep = Annotated[Actor, Depends(admin_actor)]
