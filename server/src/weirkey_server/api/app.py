import hmac
import logging
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from weirkey_server import __version__, connectors
from weirkey_server.api.routes import (
    actors,
    auth,
    evidence,
    requests,
    slack,
    systems,
    terraform,
    ui,
)
from weirkey_server.api.routes import connectors as connectors_routes
from weirkey_server.backstage import BackstageAuth
from weirkey_server.bootstrap import ensure_bootstrap_admin
from weirkey_server.config import Settings, get_settings
from weirkey_server.db import make_engine, make_session_factory
from weirkey_server.errors import WeirkeyError
from weirkey_server.evidence import compute_hash, head_ok
from weirkey_server.execution import CLEANUP_PENDING, Executor, recover, runs_itself, sweep
from weirkey_server.intake import LLMProposer, Proposer, RuleBasedProposer
from weirkey_server.models import (
    AccessRequest,
    EvidenceChainHead,
    EvidenceEvent,
    RequestStatus,
    System,
)
from weirkey_server.oidc import OidcAuth, WorkloadOidcAuth
from weirkey_server.policy import OPAPolicy, PolicyEngine, RequireApprovalPolicy
from weirkey_server.slack import Notifier, SlackClient, SlackNotifier

log = logging.getLogger(__name__)


def default_policy(settings: Settings) -> PolicyEngine:
    if settings.opa_url:
        return OPAPolicy(settings.opa_url, settings.opa_decision_path, settings.opa_timeout_seconds)
    return RequireApprovalPolicy()


logger = logging.getLogger(__name__)


def default_proposer(settings: Settings) -> Proposer:
    if settings.llm_url:
        key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None
        return LLMProposer(settings.llm_url, settings.llm_model, key, settings.llm_timeout_seconds)
    return RuleBasedProposer()


def default_notifier(settings: Settings, client: SlackClient) -> Notifier | None:
    if client.has_token and settings.slack_approval_channel:
        return SlackNotifier(client, settings.slack_approval_channel)
    return None


def default_executors(
    settings: Settings,
    session_factory: sessionmaker[Session] | None = None,
    enabled: list[connectors.Connector] | None = None,
) -> dict[str, Executor]:
    return connectors.build(settings, session_factory, enabled)


def refuse_mismatched_evidence_key(session: Session, key: bytes | None) -> None:
    """Stop startup when the key setting doesn't match how the evidence log was written: a lost
    key would switch new events to unkeyed hashes any database writer can recompute, and a key
    added to an unkeyed log would make every earlier event fail verification."""
    head = session.get(EvidenceChainHead, 1)
    last = session.get(EvidenceEvent, head.seq) if head is not None and head.seq else None
    unkeyed = last is not None and last.hash == compute_hash(
        seq=last.seq,
        prev_hash=last.prev_hash,
        event_type=last.event_type,
        request_id=last.request_id,
        actor_id=last.actor_id,
        payload=last.payload,
        created_at=last.created_at,
    )
    signed = head is not None and head.mac is not None
    last_matches_key = (
        key is not None
        and last is not None
        and hmac.compare_digest(
            last.hash,
            compute_hash(
                seq=last.seq,
                prev_hash=last.prev_hash,
                event_type=last.event_type,
                request_id=last.request_id,
                actor_id=last.actor_id,
                payload=last.payload,
                created_at=last.created_at,
                key=key,
            ),
        )
    )
    session.rollback()
    if key is None and signed:
        raise RuntimeError(
            "the evidence log was signed with WEIRKEY_EVIDENCE_KEY, which is not set: "
            "restore the key it was signed with"
        )
    if (
        key is not None
        and head is not None
        and head.mac is not None
        and (not head_ok(head, key) or (last is not None and not last_matches_key))
    ):
        raise RuntimeError(
            "WEIRKEY_EVIDENCE_KEY does not match the key that signed the evidence log: "
            "restore the key it was signed with"
        )
    if key is not None and not signed and unkeyed:
        raise RuntimeError(
            "the evidence log was written without WEIRKEY_EVIDENCE_KEY, so it fails verification "
            "with one: start keyed evidence on a new database, or unset the key and set "
            "WEIRKEY_ALLOW_UNKEYED_EVIDENCE=true to keep this log"
        )


def refuse_orphaned_requests(
    session: Session, executors: dict[str, Executor], known: frozenset[str]
) -> None:
    """Stop startup while credentials on systems whose connector is now off aren't revoked yet:
    without it Weirkey couldn't revoke them on cancellation or expiry. Tokens can outlive their
    request's expires_at until revoked, so expired requests count too, as does access a failed
    or cancelled issue left behind for the sweeper to remove."""
    off = known - set(executors)
    stmt = (
        select(AccessRequest.id, System.kind, AccessRequest.status, AccessRequest.execution)
        .join(System, AccessRequest.system_id == System.id)
        .where(
            AccessRequest.status.in_(
                [RequestStatus.EXECUTING, RequestStatus.FAILED, RequestStatus.CANCELLED]
            ),
            System.kind.in_(off),
        )
    )
    orphaned = [
        (rid, kind)
        for rid, kind, status, ex in session.execute(stmt)
        if (ex or {}).get(CLEANUP_PENDING)
        or (status is RequestStatus.EXECUTING and not runs_itself(ex or {}))
    ]
    session.rollback()
    if orphaned:
        kinds = ", ".join(sorted({kind for _, kind in orphaned}))
        ids = ", ".join(rid for rid, _ in orphaned)
        raise RuntimeError(
            f"requests {ids} hold unrevoked credentials on systems whose connector is off "
            f"({kinds}): "
            "enable it in WEIRKEY_CONNECTORS until Weirkey has revoked them"
        )


def start_sweeper(interval: float, run: Callable[[], None]) -> threading.Event:
    """Run `run` every `interval` seconds until the returned event is set."""
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval):
            try:
                run()
            except Exception:
                log.exception("sweep failed")

    threading.Thread(target=loop, name="weirkey-sweeper", daemon=True).start()
    return stop


def create_app(
    settings: Settings | None = None,
    policy: PolicyEngine | None = None,
    proposer: Proposer | None = None,
    slack_client: SlackClient | None = None,
    executors: dict[str, Executor] | None = None,
    backstage: BackstageAuth | None = None,
    oidc: OidcAuth | None = None,
    workload_oidc: WorkloadOidcAuth | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    enabled = connectors.select(settings.connectors)
    if settings.connectors is None:
        logger.warning(
            "WEIRKEY_CONNECTORS is not set: every built-in connector is enabled; "
            "list only the ones you use"
        )
    if oidc is None and (settings.oidc_issuer or settings.oidc_client_id):
        if not (settings.oidc_issuer and settings.oidc_client_id):
            raise ValueError("set both WEIRKEY_OIDC_ISSUER and WEIRKEY_OIDC_CLIENT_ID")
        oidc = OidcAuth(settings.oidc_issuer, settings.oidc_client_id, settings.oidc_user_claim)
    if workload_oidc is None and settings.workload_oidc_issuers:
        workload_oidc = WorkloadOidcAuth.from_json(settings.workload_oidc_issuers)
    key = settings.evidence_key.get_secret_value().encode() if settings.evidence_key else None
    if key is None:
        if not settings.allow_unkeyed_evidence:
            raise ValueError(
                "set WEIRKEY_EVIDENCE_KEY (generate one with: openssl rand -hex 32); "
                "for a local trial only, WEIRKEY_ALLOW_UNKEYED_EVIDENCE=true runs without it"
            )
        logger.warning(
            "WEIRKEY_EVIDENCE_KEY is not set: anyone who can write the database "
            "can rewrite the evidence log undetected"
        )
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine, evidence_key=key)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with session_factory() as session:
            refuse_mismatched_evidence_key(session, key)
            refuse_orphaned_requests(session, app.state.executors, app.state.known_connectors)
            ensure_bootstrap_admin(session, settings, oidc=oidc is not None)
        # In the background: stalled Kubernetes calls mustn't keep health checks from passing.
        app.state.recovering = threading.Thread(
            target=recover, args=(app.state.executors,), name="weirkey-recover", daemon=True
        )
        app.state.recovering.start()
        stop_oidc = oidc.start() if oidc is not None else None
        stop_workload_oidc = workload_oidc.start() if workload_oidc is not None else None
        stop = None
        if settings.sweep_interval_seconds > 0:
            stop = start_sweeper(
                settings.sweep_interval_seconds,
                lambda: sweep(session_factory, app.state.executors),
            )
        yield
        if stop is not None:
            stop.set()
        if stop_oidc is not None:
            stop_oidc.set()
        if stop_workload_oidc is not None:
            stop_workload_oidc.set()
        engine.dispose()

    app = FastAPI(title="Weirkey", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.policy = policy or default_policy(settings)
    app.state.proposer = proposer or default_proposer(settings)
    token = settings.slack_bot_token
    app.state.slack = slack_client or SlackClient(
        token.get_secret_value() if token else None, settings.slack_api_url
    )
    app.state.notifier = default_notifier(settings, app.state.slack)
    app.state.connectors = enabled
    app.state.known_connectors = frozenset([*connectors.BUILTIN, *connectors.plugins()])
    app.state.executors = (
        default_executors(settings, session_factory, enabled) if executors is None else executors
    )
    if backstage is None and settings.backstage_public_key:
        backstage = BackstageAuth(settings.backstage_public_key)
    app.state.backstage = backstage
    app.state.oidc = oidc
    app.state.workload_oidc = workload_oidc

    @app.exception_handler(WeirkeyError)
    async def _domain_error(_: Request, exc: WeirkeyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.get("/healthz", tags=["health"])
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    for module in (auth, actors, systems, requests, evidence, slack, connectors_routes):
        app.include_router(module.router)
    if any(c.name == "terraform" and c.runners for c in enabled):
        app.include_router(terraform.router)
    if settings.ui_enabled:
        app.include_router(ui.router)
    return app
