from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="WEIRKEY_", env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./weirkey.db"
    bootstrap_admin_name: str = "admin"
    bootstrap_admin_token: SecretStr | None = None
    default_request_ttl_seconds: int = 3600
    max_request_ttl_seconds: int = 8 * 3600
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
    kubeconfig: str | None = None
    sweep_interval_seconds: float = 30.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
