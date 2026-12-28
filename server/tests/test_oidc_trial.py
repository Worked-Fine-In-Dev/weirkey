"""The trial Keycloak realm Compose and the end-to-end tests sign in with."""

import json
import re
import shutil
import socket
import ssl
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
REALM = ROOT / "deploy" / "keycloak" / "weirkey-realm.json"
CERTS = ROOT / "deploy" / "keycloak" / "trial-certs.sh"
QUICKSTART = ROOT / "docs" / "quickstart.md"
E2E = ROOT / "scripts" / "e2e-server.sh"
COMPOSE = ROOT / "docker-compose.keycloak.yml"
PINNED_KEYCLOAK = re.compile(r"quay\.io/keycloak/keycloak:[\w.-]+@sha256:[0-9a-f]{64}")


def test_nothing_runs_a_script_it_downloaded_from_the_repository() -> None:
    docs = [ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]
    workflows = list((ROOT / ".github").rglob("*.yml"))
    for path in [*docs, *(ROOT / "scripts").iterdir(), *workflows]:
        text = path.read_text()
        assert "dev-oidc" not in text, path.relative_to(ROOT)
        if path in workflows:
            continue
        for url in re.findall(r"https://raw\.githubusercontent\.com/[^\s\")]+", text):
            assert url.endswith((".png", ".gif", ".svg")), url
    assert not (ROOT / "scripts" / "dev-oidc.py").exists()


def test_every_keycloak_is_the_same_image_pinned_by_digest() -> None:
    refs = set()
    for path in (E2E, COMPOSE):
        text = path.read_text()
        mentions = re.findall(r"quay\.io/keycloak/keycloak\S*", text)
        assert mentions, path.relative_to(ROOT)
        for ref in mentions:
            assert PINNED_KEYCLOAK.fullmatch(ref), f"{path.relative_to(ROOT)}: {ref}"
            refs.add(ref)
    compose = yaml.safe_load(COMPOSE.read_text())
    refs.add(compose["services"]["keycloak"]["image"])
    assert len(refs) == 1, refs


def test_the_quickstart_needs_no_docker_or_identity_provider_before_kubernetes() -> None:
    """Admins sign in with tokens they enrolled, so steps 1-5 need only the server."""
    quickstart = QUICKSTART.read_text()
    before_kind = quickstart[quickstart.index("## 1.") : quickstart.index("## 6.")]
    for needs in ("docker", "keycloak", "WEIRKEY_OIDC_ISSUER", "SSL_CERT_FILE"):
        assert needs.lower() not in before_kind.lower(), needs
    assert "export WEIRKEY_ALLOW_ENROLLED_TOKENS=true" in before_kind
    assert before_kind.count("--admin --token-sha256") == 2
    assert "unset WEIRKEY_BOOTSTRAP_ADMIN_TOKEN" in before_kind
    assert "security.md#signing-in-without-oidc" in quickstart


def test_the_quickstart_runs_the_cli_from_its_own_release() -> None:
    """uvx reuses a cached CLI, which may predate `weirkey token new`."""
    quickstart = QUICKSTART.read_text()
    assert 'weirkey() { uvx "weirkey@$WEIRKEY_VERSION" "$@"; }' in quickstart
    assert "uvx weirkey " not in quickstart


def test_the_trial_realm_signs_in_as_weirkey_login_does() -> None:
    realm = json.loads(REALM.read_text())
    (client,) = realm["clients"]
    assert client["clientId"] == "weirkey"
    assert client["publicClient"] is True
    assert client["attributes"]["oauth2.device.authorization.grant.enabled"] == "true"
    assert client["attributes"]["pkce.code.challenge.method"] == "S256"
    docs = (ROOT / "docs" / "guides" / "oidc.md").read_text()
    for user in realm["users"]:
        assert f"oidc:{user['id']}" in docs, user["username"]


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_the_trial_certificate_passes_strict_verification(tmp_path: Path) -> None:
    subprocess.run(["bash", str(CERTS), str(tmp_path)], check=True)  # noqa: S603, S607
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["ca-bundle.pem", "ca.pem", "tls.key", "tls.pem"]
    bundle = (tmp_path / "ca-bundle.pem").read_text()
    assert bundle.endswith((tmp_path / "ca.pem").read_text())
    assert bundle.count("BEGIN CERTIFICATE") > 1, "the bundle must keep the public roots"
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(tmp_path / "tls.pem", tmp_path / "tls.key")
    client = ssl.create_default_context(cafile=tmp_path / "ca-bundle.pem")
    client.verify_flags |= ssl.VERIFY_X509_STRICT
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def accept() -> None:
            conn, _ = listener.accept()
            with server.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)

        thread = threading.Thread(target=accept)
        thread.start()
        with (
            socket.create_connection(listener.getsockname()) as raw,
            client.wrap_socket(raw, server_hostname="localhost") as tls,
        ):
            tls.sendall(b"x")
        thread.join()


def test_weirkey_trusts_the_public_roots_too() -> None:
    """SSL_CERT_FILE replaces the roots, so the trial CA alone would break other HTTPS calls."""
    for path in (E2E, COMPOSE):
        for value in re.findall(r"SSL_CERT_FILE[=:] ?(\S+)", path.read_text()):
            assert value.endswith("ca-bundle.pem"), f"{path.relative_to(ROOT)}: {value}"
