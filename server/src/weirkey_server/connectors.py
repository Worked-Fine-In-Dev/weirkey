"""Connectors: the executors that reach infrastructure, loaded only when enabled.

`WEIRKEY_CONNECTORS` lists them, e.g. `kubernetes,terraform:github-actions,ack`. A connector's
name is the `kind` of the systems it serves. `terraform` enables every Terraform runner;
`terraform:<runner>` enables only the runners named. Unset, every built-in connector is enabled;
empty, none is. Modules of connectors that aren't enabled are never imported.

Other packages add connectors through the `weirkey_server.connectors` entry point group: the
entry point's name is the system kind, and its value a callable taking the settings and the
session factory and returning an `Executor`. They load only when listed.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import EntryPoint, entry_points
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session, sessionmaker

from weirkey_server.config import Settings
from weirkey_server.execution import Executor

if TYPE_CHECKING:
    from weirkey_server.gitops import ArgoCd, GitRepo
    from weirkey_server.terraform import Runner
    from weirkey_server.terraform.pipeline import Runs

log = logging.getLogger(__name__)
ENTRY_POINT_GROUP = "weirkey_server.connectors"
SessionFactory = sessionmaker[Session] | None


def _secret(value: Any) -> str | None:
    return value.get_secret_value() if value is not None else None


class _Context:
    """What several connectors share, built on first use."""

    def __init__(self, settings: Settings, session_factory: SessionFactory) -> None:
        self.settings, self.session_factory = settings, session_factory
        self._gitops: tuple[GitRepo, ArgoCd] | None = None

    def runs(self, token: Any) -> "Runs | None":
        from weirkey_server.terraform.pipeline import Runs  # noqa: PLC0415

        return Runs(self.session_factory) if self.session_factory and token else None

    def gitops(self) -> "tuple[GitRepo, ArgoCd]":
        if self._gitops is None:
            from weirkey_server.gitops import ArgoCd, GitRepo  # noqa: PLC0415

            s = self.settings
            token = _secret(s.gitops_token)
            git = GitRepo(token, s.gitops_username, s.gitops_author_name, s.gitops_author_email)
            self._gitops = (git, ArgoCd(s.argocd_url, _secret(s.argocd_token)))
        return self._gitops


def _hcp(c: _Context) -> "Runner":
    from weirkey_server.terraform.hcp import HcpTerraform  # noqa: PLC0415

    s = c.settings
    return HcpTerraform(_secret(s.hcp_terraform_token), s.hcp_terraform_address)


def _spacelift(c: _Context) -> "Runner":
    from weirkey_server.terraform.spacelift import Spacelift  # noqa: PLC0415

    s = c.settings
    return Spacelift(
        s.spacelift_endpoint, s.spacelift_api_key_id, _secret(s.spacelift_api_key_secret)
    )


def _atlantis(c: _Context) -> "Runner":
    from weirkey_server.terraform.atlantis import Atlantis  # noqa: PLC0415

    s = c.settings
    return Atlantis(s.atlantis_url, _secret(s.atlantis_token), c.runs(s.atlantis_runner_token))


def _github(c: _Context) -> "Runner":
    from weirkey_server.terraform.github_actions import GitHubActions  # noqa: PLC0415

    s = c.settings
    return GitHubActions(_secret(s.github_actions_token), s.github_api_url, c.runs(s.runner_token))


def _gitlab(c: _Context) -> "Runner":
    from weirkey_server.terraform.gitlab_ci import GitLabCi  # noqa: PLC0415

    s = c.settings
    return GitLabCi(_secret(s.gitlab_token), s.gitlab_url, c.runs(s.runner_token))


def _azure_devops(c: _Context) -> "Runner":
    from weirkey_server.terraform.azure_devops import AzureDevOps  # noqa: PLC0415

    s = c.settings
    return AzureDevOps(_secret(s.azure_devops_token), s.azure_devops_url, c.runs(s.runner_token))


def _jenkins(c: _Context) -> "Runner":
    from weirkey_server.terraform.jenkins import Jenkins  # noqa: PLC0415

    s = c.settings
    return Jenkins(s.jenkins_url, s.jenkins_user, _secret(s.jenkins_token), c.runs(s.runner_token))


def _bitbucket(c: _Context) -> "Runner":
    from weirkey_server.terraform.bitbucket_pipelines import BitbucketPipelines  # noqa: PLC0415

    s = c.settings
    return BitbucketPipelines(
        _secret(s.bitbucket_token), s.bitbucket_user, s.bitbucket_api_url, c.runs(s.runner_token)
    )


def _circleci(c: _Context) -> "Runner":
    from weirkey_server.terraform.circleci import CircleCi  # noqa: PLC0415

    s = c.settings
    return CircleCi(_secret(s.circleci_token), s.circleci_url, c.runs(s.runner_token))


def _codebuild(c: _Context) -> "Runner":
    from weirkey_server.terraform.codebuild import CodeBuild  # noqa: PLC0415

    return CodeBuild(c.runs(c.settings.runner_token))


def _cloud_build(c: _Context) -> "Runner":
    from weirkey_server.terraform.cloud_build import CloudBuild  # noqa: PLC0415

    return CloudBuild(c.runs(c.settings.runner_token))


def _buildkite(c: _Context) -> "Runner":
    from weirkey_server.terraform.buildkite import Buildkite  # noqa: PLC0415

    s = c.settings
    return Buildkite(_secret(s.buildkite_token), s.buildkite_api_url, c.runs(s.runner_token))


def _teamcity(c: _Context) -> "Runner":
    from weirkey_server.terraform.teamcity import TeamCity  # noqa: PLC0415

    s = c.settings
    return TeamCity(_secret(s.teamcity_token), s.teamcity_url, c.runs(s.runner_token))


def _tekton(c: _Context) -> "Runner":
    from weirkey_server.terraform.tekton import Tekton  # noqa: PLC0415

    s = c.settings
    return Tekton(s.kubeconfig, s.tekton_dashboard_url, c.runs(s.runner_token))


def _argo(c: _Context) -> "Runner":
    from weirkey_server.terraform.argo import Argo  # noqa: PLC0415

    s = c.settings
    return Argo(s.kubeconfig, s.argo_url, c.runs(s.runner_token))


def _harness(c: _Context) -> "Runner":
    from weirkey_server.terraform.harness import Harness  # noqa: PLC0415

    s = c.settings
    return Harness(_secret(s.harness_token), s.harness_url, c.runs(s.runner_token))


def _flux(c: _Context) -> "Runner":
    from weirkey_server.terraform.flux import Flux  # noqa: PLC0415

    return Flux(c.settings.kubeconfig, approvals=c.session_factory)


RUNNERS: dict[str, Callable[[_Context], "Runner"]] = {
    "hcp-terraform": _hcp,
    "spacelift": _spacelift,
    "atlantis": _atlantis,
    "github-actions": _github,
    "gitlab-ci": _gitlab,
    "azure-devops": _azure_devops,
    "jenkins": _jenkins,
    "bitbucket-pipelines": _bitbucket,
    "circleci": _circleci,
    "aws-codebuild": _codebuild,
    "google-cloud-build": _cloud_build,
    "buildkite": _buildkite,
    "teamcity": _teamcity,
    "tekton": _tekton,
    "argo": _argo,
    "harness": _harness,
    "flux": _flux,
}


def _kubernetes(c: _Context, _: tuple[str, ...]) -> Executor:
    from weirkey_server.k8s import KubernetesExecutor  # noqa: PLC0415

    s = c.settings
    return KubernetesExecutor(s.kubeconfig, access_namespace=s.kubernetes_access_namespace)


def _terraform(c: _Context, runners: tuple[str, ...]) -> Executor:
    from weirkey_server.terraform import TerraformExecutor  # noqa: PLC0415

    return TerraformExecutor({name: RUNNERS[name](c) for name in runners})


def _controller(module: str, cls: str) -> Callable[[_Context, tuple[str, ...]], Executor]:
    def build(c: _Context, _: tuple[str, ...]) -> Executor:
        from importlib import import_module  # noqa: PLC0415

        git, argocd = c.gitops()
        executor: Executor = getattr(import_module(module), cls)(
            c.settings.kubeconfig, git=git, argocd=argocd
        )
        return executor

    return build


def _argocd(c: _Context, _: tuple[str, ...]) -> Executor:
    from weirkey_server.argocd import ArgoCdExecutor  # noqa: PLC0415

    return ArgoCdExecutor(c.gitops()[1])


def _flux_apps(c: _Context, _: tuple[str, ...]) -> Executor:
    from weirkey_server.flux import FluxAppsExecutor  # noqa: PLC0415

    return FluxAppsExecutor(c.settings.kubeconfig)


BUILTIN: dict[str, Callable[[_Context, tuple[str, ...]], Executor]] = {
    "kubernetes": _kubernetes,
    "terraform": _terraform,
    "argocd": _argocd,
    "flux": _flux_apps,
    "ack": _controller("weirkey_server.controllers", "AckExecutor"),
    "aso": _controller("weirkey_server.controllers", "AsoExecutor"),
    "kcc": _controller("weirkey_server.controllers", "KccExecutor"),
    "crossplane": _controller("weirkey_server.controllers", "CrossplaneExecutor"),
}


@dataclass(frozen=True)
class Connector:
    name: str
    # The Terraform runners enabled; None for other connectors.
    runners: tuple[str, ...] | None = None
    # The distribution that provides a plugin connector, and its version; None for built-ins.
    package: str | None = None
    version: str | None = None


def plugins() -> dict[str, EntryPoint]:
    """Connectors other installed packages provide, by name. Listing them imports nothing."""
    return {ep.name: ep for ep in entry_points(group=ENTRY_POINT_GROUP) if ep.name not in BUILTIN}


def select(spec: str | None, available: dict[str, EntryPoint] | None = None) -> list[Connector]:
    """The connectors `WEIRKEY_CONNECTORS` enables. Raises ValueError for unknown names."""
    if spec is None:
        return [
            Connector(name, tuple(RUNNERS) if name == "terraform" else None) for name in BUILTIN
        ]
    available = plugins() if available is None else available
    names: list[str] = []
    runners: set[str] = set()
    for item in spec.replace(",", " ").split():
        name, sep, runner = item.partition(":")
        if name not in BUILTIN and name not in available:
            known = ", ".join([*BUILTIN, *sorted(available)])
            raise ValueError(f"WEIRKEY_CONNECTORS: unknown connector {name!r}; known: {known}")
        if sep and name != "terraform":
            raise ValueError(f"WEIRKEY_CONNECTORS: only terraform takes runners, not {item!r}")
        if sep and runner not in RUNNERS:
            raise ValueError(
                f"WEIRKEY_CONNECTORS: unknown Terraform runner {runner!r}; "
                f"known: {', '.join(RUNNERS)}"
            )
        if name == "terraform":
            runners.update([runner] if sep else RUNNERS)
        if name not in names:
            names.append(name)
    out = []
    for name in names:
        if name == "terraform":
            out.append(Connector(name, tuple(r for r in RUNNERS if r in runners)))
        elif name in BUILTIN:
            out.append(Connector(name))
        else:
            dist = available[name].dist
            out.append(Connector(name, None, dist.name, dist.version) if dist else Connector(name))
    return out


def build(
    settings: Settings,
    session_factory: SessionFactory = None,
    connectors: list[Connector] | None = None,
) -> dict[str, Executor]:
    """An executor for each enabled connector, keyed by the system kind it serves."""
    enabled = select(settings.connectors) if connectors is None else connectors
    context = _Context(settings, session_factory)
    executors: dict[str, Executor] = {}
    available: dict[str, EntryPoint] | None = None
    for c in enabled:
        if c.name in BUILTIN:
            executors[c.name] = BUILTIN[c.name](context, c.runners or ())
        else:
            available = plugins() if available is None else available
            executors[c.name] = available[c.name].load()(settings, session_factory)
    return executors
