import logging
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, sessionmaker

from weirkey_server import __version__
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
from weirkey_server.backstage import BackstageAuth
from weirkey_server.bootstrap import ensure_bootstrap_admin
from weirkey_server.config import Settings, get_settings
from weirkey_server.controllers import AckExecutor, AsoExecutor, KccExecutor
from weirkey_server.db import make_engine, make_session_factory
from weirkey_server.errors import WeirkeyError
from weirkey_server.execution import Executor, sweep
from weirkey_server.gitops import ArgoCd, GitRepo
from weirkey_server.intake import LLMProposer, Proposer, RuleBasedProposer
from weirkey_server.k8s import KubernetesExecutor
from weirkey_server.oidc import OidcAuth
from weirkey_server.policy import OPAPolicy, PolicyEngine, RequireApprovalPolicy
from weirkey_server.slack import Notifier, SlackClient, SlackNotifier
from weirkey_server.terraform import Runner, TerraformExecutor
from weirkey_server.terraform.argo import Argo
from weirkey_server.terraform.atlantis import Atlantis
from weirkey_server.terraform.azure_devops import AzureDevOps
from weirkey_server.terraform.bitbucket_pipelines import BitbucketPipelines
from weirkey_server.terraform.buildkite import Buildkite
from weirkey_server.terraform.circleci import CircleCi
from weirkey_server.terraform.cloud_build import CloudBuild
from weirkey_server.terraform.codebuild import CodeBuild
from weirkey_server.terraform.flux import Flux
from weirkey_server.terraform.github_actions import GitHubActions
from weirkey_server.terraform.gitlab_ci import GitLabCi
from weirkey_server.terraform.harness import Harness
from weirkey_server.terraform.hcp import HcpTerraform
from weirkey_server.terraform.jenkins import Jenkins
from weirkey_server.terraform.pipeline import Runs
from weirkey_server.terraform.spacelift import Spacelift
from weirkey_server.terraform.teamcity import TeamCity
from weirkey_server.terraform.tekton import Tekton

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
    settings: Settings, session_factory: sessionmaker[Session] | None = None
) -> dict[str, Executor]:
    token = settings.hcp_terraform_token
    hcp = HcpTerraform(token.get_secret_value() if token else None, settings.hcp_terraform_address)
    secret = settings.spacelift_api_key_secret
    spacelift = Spacelift(
        settings.spacelift_endpoint,
        settings.spacelift_api_key_id,
        secret.get_secret_value() if secret else None,
    )
    runs = Runs(session_factory) if session_factory and settings.runner_token else None
    atlantis_runs = (
        Runs(session_factory) if session_factory and settings.atlantis_runner_token else None
    )
    atlantis_token = settings.atlantis_token
    atlantis = Atlantis(
        settings.atlantis_url,
        atlantis_token.get_secret_value() if atlantis_token else None,
        atlantis_runs,
    )
    gh_token = settings.github_actions_token
    github = GitHubActions(
        gh_token.get_secret_value() if gh_token else None, settings.github_api_url, runs
    )
    gl_token = settings.gitlab_token
    gitlab = GitLabCi(gl_token.get_secret_value() if gl_token else None, settings.gitlab_url, runs)
    ado_token = settings.azure_devops_token
    azure_devops = AzureDevOps(
        ado_token.get_secret_value() if ado_token else None, settings.azure_devops_url, runs
    )
    jenkins_token = settings.jenkins_token
    jenkins = Jenkins(
        settings.jenkins_url,
        settings.jenkins_user,
        jenkins_token.get_secret_value() if jenkins_token else None,
        runs,
    )
    bb_token = settings.bitbucket_token
    bitbucket = BitbucketPipelines(
        bb_token.get_secret_value() if bb_token else None,
        settings.bitbucket_user,
        settings.bitbucket_api_url,
        runs,
    )
    circle_token = settings.circleci_token
    circleci = CircleCi(
        circle_token.get_secret_value() if circle_token else None, settings.circleci_url, runs
    )
    bk_token = settings.buildkite_token
    buildkite = Buildkite(
        bk_token.get_secret_value() if bk_token else None, settings.buildkite_api_url, runs
    )
    harness_token = settings.harness_token
    harness = Harness(
        harness_token.get_secret_value() if harness_token else None, settings.harness_url, runs
    )
    tc_token = settings.teamcity_token
    teamcity = TeamCity(
        tc_token.get_secret_value() if tc_token else None, settings.teamcity_url, runs
    )
    runners: list[Runner] = [
        hcp,
        spacelift,
        atlantis,
        github,
        gitlab,
        azure_devops,
        jenkins,
        bitbucket,
        circleci,
        CodeBuild(runs),
        CloudBuild(runs),
        buildkite,
        teamcity,
        Tekton(settings.kubeconfig, settings.tekton_dashboard_url, runs),
        Argo(settings.kubeconfig, settings.argo_url, runs),
        harness,
        Flux(settings.kubeconfig),
    ]
    git_token, argocd_token = settings.gitops_token, settings.argocd_token
    git = GitRepo(
        git_token.get_secret_value() if git_token else None,
        settings.gitops_username,
        settings.gitops_author_name,
        settings.gitops_author_email,
    )
    argocd = ArgoCd(settings.argocd_url, argocd_token.get_secret_value() if argocd_token else None)
    return {
        "kubernetes": KubernetesExecutor(
            settings.kubeconfig, access_namespace=settings.kubernetes_access_namespace
        ),
        "terraform": TerraformExecutor({r.name: r for r in runners}),
        "ack": AckExecutor(settings.kubeconfig, git=git, argocd=argocd),
        "aso": AsoExecutor(settings.kubeconfig, git=git, argocd=argocd),
        "kcc": KccExecutor(settings.kubeconfig, git=git, argocd=argocd),
    }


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
) -> FastAPI:
    settings = settings or get_settings()
    if oidc is None and (settings.oidc_issuer or settings.oidc_client_id):
        if not (settings.oidc_issuer and settings.oidc_client_id):
            raise ValueError("set both WEIRKEY_OIDC_ISSUER and WEIRKEY_OIDC_CLIENT_ID")
        oidc = OidcAuth(settings.oidc_issuer, settings.oidc_client_id, settings.oidc_user_claim)
    engine = make_engine(settings.database_url)
    key = settings.evidence_key.get_secret_value().encode() if settings.evidence_key else None
    if key is None:
        logger.warning(
            "WEIRKEY_EVIDENCE_KEY is not set: anyone who can write the database "
            "can rewrite the evidence log undetected"
        )
    session_factory = make_session_factory(engine, evidence_key=key)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with session_factory() as session:
            ensure_bootstrap_admin(session, settings)
        stop_oidc = oidc.start() if oidc is not None else None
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
    app.state.executors = (
        default_executors(settings, session_factory) if executors is None else executors
    )
    if backstage is None and settings.backstage_auth_url:
        backstage = BackstageAuth(settings.backstage_auth_url)
    app.state.backstage = backstage
    app.state.oidc = oidc

    @app.exception_handler(WeirkeyError)
    async def _domain_error(_: Request, exc: WeirkeyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.get("/healthz", tags=["health"])
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    for module in (auth, actors, systems, requests, evidence, slack, terraform):
        app.include_router(module.router)
    if settings.ui_enabled:
        app.include_router(ui.router)
    return app
