"""Read the Weirkey token from a cloud secret manager, for jobs with a cloud identity.

`WEIRKEY_TOKEN_SECRET` names the secret; the job's own identity reads it:

- AWS Secrets Manager: `arn:aws:secretsmanager:<region>:<account>:secret:<name>` (`weirkey[aws]`)
- Google Secret Manager: `projects/<project>/secrets/<name>[/versions/<v>]` (`weirkey[gcp]`)
- Azure Key Vault: `https://<vault>.vault.azure.net/secrets/<name>[/<version>]` (`weirkey[azure]`)
"""

import re
from typing import Any

from weirkey.client import WeirkeyError

_GCP = re.compile(r"projects/[^/]+/secrets/[^/]+(/versions/[^/]+)?")
_AZURE = re.compile(r"https://([a-z0-9-]+\.vault\.[a-z0-9.]+)/secrets/([^/?#]+)(?:/([^/?#]+))?/?")


def read_secret(ref: str) -> str:
    """Return the secret `ref` names, read with the ambient cloud identity."""
    try:
        if ref.startswith("arn:aws:secretsmanager:"):
            return _aws(ref)
        if _GCP.fullmatch(ref):
            return _gcp(ref)
        if m := _AZURE.fullmatch(ref):
            return _azure(f"https://{m[1]}", m[2], m[3])
    except ImportError as exc:
        extra = (
            "aws" if ref.startswith("arn:") else "gcp" if ref.startswith("projects/") else "azure"
        )
        raise WeirkeyError(f"pip install 'weirkey[{extra}]' to read {ref}") from exc
    raise WeirkeyError(
        f"unrecognised secret {ref!r}: use an AWS Secrets Manager ARN, "
        "projects/<p>/secrets/<name>, or https://<vault>.vault.azure.net/secrets/<name>"
    )


def _aws(arn: str) -> str:
    import boto3

    region = arn.split(":")[3]
    value: Any = boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=arn)
    if "SecretString" not in value:
        raise WeirkeyError(f"{arn} holds binary data, not a token")
    return str(value["SecretString"])


def _gcp(name: str) -> str:
    from google.cloud import secretmanager

    if "/versions/" not in name:
        name += "/versions/latest"
    client = secretmanager.SecretManagerServiceClient()
    response = client.access_secret_version(request={"name": name})
    return str(response.payload.data.decode("utf-8"))


def _azure(vault_url: str, name: str, version: str | None) -> str:
    from azure.identity import DefaultAzureCredential
    from azure.keyvault.secrets import SecretClient

    with (
        DefaultAzureCredential() as credential,
        SecretClient(vault_url=vault_url, credential=credential) as client,
    ):
        value = client.get_secret(name, version).value
    if value is None:
        raise WeirkeyError(f"{vault_url}/secrets/{name} has no value")
    return str(value)
