from functools import lru_cache

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="WEIRKEY_", env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./weirkey.db"
    bootstrap_admin_name: str = "admin"
    bootstrap_admin_token: SecretStr | None = None
    evidence_key: SecretStr | None = None
    allow_unkeyed_evidence: bool = False
    default_request_ttl_seconds: int = 3600
    max_request_ttl_seconds: int = 8 * 3600
    default_token_ttl_days: int = Field(default=90, ge=1)
    max_token_ttl_days: int = Field(default=365, ge=1)
    opa_url: str | None = None
    opa_decision_path: str = "weirkey/decision"
    opa_timeout_seconds: float = 5.0
    llm_url: str | None = None
    llm_model: str = "gpt-4o-mini"
    llm_api_key: SecretStr | None = None
    llm_timeout_seconds: float = 20.0
    slack_signing_secret: SecretStr | None = None
    slack_bot_token: SecretStr | None = None
    slack_approval_channel: str | None = None
    slack_api_url: str = "https://slack.com/api"
    backstage_public_key: str | None = None
    # Replaced by backstage_public_key; set only to explain the upgrade at startup.
    backstage_auth_url: str | None = None
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_user_claim: str = "sub"
    # JSON array of trusted workload OIDC issuers for `agent` actors:
    # [{"name": "github", "issuer": "https://...", "audience": "...", "jwks_uri": "https://..."}]
    workload_oidc_issuers: str | None = None
    # Off: admins sign in with OIDC. On: they may also sign in with tokens they enrolled by hash.
    allow_enrolled_tokens: bool = False
    ui_enabled: bool = True
    # Unset enables every built-in connector; see weirkey_server.connectors.
    connectors: str | None = None
    kubeconfig: str | None = None
    kubernetes_access_namespace: str | None = None
    hcp_terraform_token: SecretStr | None = None
    hcp_terraform_address: str = "https://app.terraform.io"
    spacelift_endpoint: str | None = None
    spacelift_api_key_id: str | None = None
    spacelift_api_key_secret: SecretStr | None = None
    atlantis_url: str | None = None
    atlantis_token: SecretStr | None = None
    github_actions_token: SecretStr | None = None
    github_api_url: str = "https://api.github.com"
    gitlab_token: SecretStr | None = None
    gitlab_url: str = "https://gitlab.com"
    azure_devops_token: SecretStr | None = None
    azure_devops_url: str = "https://dev.azure.com"
    jenkins_url: str | None = None
    jenkins_user: str | None = None
    jenkins_token: SecretStr | None = None
    bitbucket_token: SecretStr | None = None
    bitbucket_user: str | None = None
    bitbucket_api_url: str = "https://api.bitbucket.org/2.0"
    circleci_token: SecretStr | None = None
    circleci_url: str = "https://circleci.com"
    buildkite_token: SecretStr | None = None
    buildkite_api_url: str = "https://api.buildkite.com"
    harness_token: SecretStr | None = None
    harness_url: str = "https://app.harness.io"
    teamcity_url: str | None = None
    teamcity_token: SecretStr | None = None
    tekton_dashboard_url: str | None = None
    argo_url: str | None = None
    runner_token: SecretStr | None = None
    atlantis_runner_token: SecretStr | None = None
    gitops_token: SecretStr | None = None
    gitops_username: str = "x-access-token"
    gitops_author_name: str = "Weirkey"
    gitops_author_email: str = "weirkey@weirkey.invalid"
    argocd_url: str | None = None
    argocd_token: SecretStr | None = None
    sweep_interval_seconds: float = 30.0

    @field_validator(
        "bootstrap_admin_token",
        "evidence_key",
        "runner_token",
        "atlantis_runner_token",
    )
    @classmethod
    def _long_enough(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < MIN_SECRET_LENGTH:
            raise ValueError(
                f"must be at least {MIN_SECRET_LENGTH} characters; "
                "generate one with: openssl rand -hex 32"
            )
        return value

    @field_validator("backstage_auth_url")
    @classmethod
    def _backstage_auth_url_removed(cls, value: str | None) -> str | None:
        if value:
            raise ValueError(
                "Weirkey no longer accepts forwarded Backstage tokens: install "
                "backstage-plugin-weirkey-backend and set WEIRKEY_BACKSTAGE_PUBLIC_KEY instead"
            )
        return value

    @model_validator(mode="after")
    def _token_ttls(self) -> "Settings":
        if self.default_token_ttl_days > self.max_token_ttl_days:
            raise ValueError("default_token_ttl_days cannot exceed max_token_ttl_days")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
