"""WEIRKEY_TOKEN_SECRET: the Client reads its token from a cloud secret manager."""

import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from weirkey import Client, WeirkeyError
from weirkey.secrets import read_secret

AWS = "arn:aws:secretsmanager:eu-west-1:123456789012:secret:weirkey-token-AbCdEf"
GCP = "projects/ml-prod/secrets/weirkey-token"
AZURE = "https://ml-vault.vault.azure.net/secrets/weirkey-token"


def bearer(wk: Client) -> str:
    """The Authorization header the client sends, whether set as a header or by an httpx auth."""
    request = wk._http.build_request("GET", "/")
    if auth := wk._http.auth:
        request = next(auth.auth_flow(request))
    return request.headers["Authorization"]


def fake_modules(monkeypatch: pytest.MonkeyPatch, **mods: Any) -> None:
    for name, attrs in mods.items():
        parent = None
        parts = name.split(".")
        for i in range(1, len(parts) + 1):
            mod = ModuleType(".".join(parts[:i]))
            if i == len(parts):
                mod.__dict__.update(attrs)
            monkeypatch.setitem(
                sys.modules,
                mod.__name__,
                sys.modules.get(mod.__name__, mod) if i < len(parts) else mod,
            )
            if parent is not None:
                setattr(parent, parts[i - 1], sys.modules[mod.__name__])
            parent = sys.modules[mod.__name__]


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []

    class SecretsManager:
        def get_secret_value(self, SecretId: str) -> dict[str, str]:  # noqa: N803
            seen.append(("aws", SecretId))
            return {"SecretString": "aws-token\n"}

    def boto_client(service: str, region_name: str) -> SecretsManager:
        seen.append((service, region_name))
        return SecretsManager()

    class SecretManagerServiceClient:
        def access_secret_version(self, request: dict[str, str]) -> Any:
            seen.append(("gcp", request["name"]))
            return SimpleNamespace(payload=SimpleNamespace(data=b"gcp-token"))

    class Closing:
        def __enter__(self) -> "Closing":
            return self

        def __exit__(self, *exc: object) -> None:
            seen.append(("closed", type(self).__name__))

    class DefaultAzureCredential(Closing):
        pass

    class SecretClient(Closing):
        def __init__(self, vault_url: str, credential: Any) -> None:
            assert isinstance(credential, DefaultAzureCredential)
            seen.append(("azure", vault_url))

        def get_secret(self, name: str, version: str | None) -> Any:
            seen.append(("azure", name, version))
            return SimpleNamespace(value="azure-token")

    fake_modules(
        monkeypatch,
        boto3={"client": boto_client},
        **{
            "google.cloud.secretmanager": {
                "SecretManagerServiceClient": SecretManagerServiceClient
            },
            "azure.identity": {"DefaultAzureCredential": DefaultAzureCredential},
            "azure.keyvault.secrets": {"SecretClient": SecretClient},
        },
    )
    return seen


def test_aws_secret_uses_the_arns_region(calls: list[Any]) -> None:
    assert read_secret(AWS) == "aws-token\n"
    assert calls == [("secretsmanager", "eu-west-1"), ("aws", AWS)]


def test_gcp_secret_defaults_to_the_latest_version(calls: list[Any]) -> None:
    assert read_secret(GCP) == "gcp-token"
    assert read_secret(GCP + "/versions/3") == "gcp-token"
    assert calls == [("gcp", GCP + "/versions/latest"), ("gcp", GCP + "/versions/3")]


def test_azure_secret_with_and_without_a_version(calls: list[Any]) -> None:
    assert read_secret(AZURE) == "azure-token"
    assert read_secret(AZURE + "/0123abcd") == "azure-token"
    gets = [c for c in calls if c[0] == "azure"]
    vault = "https://ml-vault.vault.azure.net"
    assert gets == [
        ("azure", vault),
        ("azure", "weirkey-token", None),
        ("azure", vault),
        ("azure", "weirkey-token", "0123abcd"),
    ]
    assert ("closed", "DefaultAzureCredential") in calls


@pytest.mark.parametrize(
    "ref",
    [
        "weirkey-token",
        "https://evil.example.com/secrets/weirkey-token",
        "projects/p/secrets/s/versions/1/extra",
    ],
)
def test_unrecognised_reference_is_refused(ref: str) -> None:
    with pytest.raises(WeirkeyError, match="unrecognised secret"):
        read_secret(ref)


def test_missing_library_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(WeirkeyError, match=r"weirkey\[aws\]"):
        read_secret(AWS)


def test_client_reads_the_token_secret(calls: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEIRKEY_TOKEN", raising=False)
    monkeypatch.setenv("WEIRKEY_TOKEN_SECRET", AWS)
    with Client("https://weirkey.test") as wk:
        assert bearer(wk) == "Bearer aws-token"


def test_explicit_token_wins_over_the_secret(
    calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEIRKEY_TOKEN", "plain")
    monkeypatch.setenv("WEIRKEY_TOKEN_SECRET", AWS)
    with Client("https://weirkey.test") as wk:
        assert bearer(wk) == "Bearer plain"
    assert calls == []


def test_cli_uses_the_token_secret(calls: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from weirkey import cli

    monkeypatch.delenv("WEIRKEY_TOKEN", raising=False)
    monkeypatch.setenv("WEIRKEY_TOKEN_SECRET", AWS)
    monkeypatch.setenv("WEIRKEY_API_URL", "https://weirkey.test")
    with cli.make_client() as wk:
        assert bearer(wk) == "Bearer aws-token"
