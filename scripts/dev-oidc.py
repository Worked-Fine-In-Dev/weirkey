"""A local OpenID Connect issuer for trying Weirkey and for its end-to-end tests; never production.

Whoever runs it can sign in as anyone linked to it, so point only a throwaway server at it.

    python dev-oidc.py serve DIR [--port 8443]   # serves https://localhost:PORT until stopped
    python dev-oidc.py token DIR SUB             # prints an ID token for user SUB (1 hour)

Start the server with WEIRKEY_OIDC_ISSUER=$(cat DIR/issuer), WEIRKEY_OIDC_CLIENT_ID=weirkey-dev
and SSL_CERT_FILE=DIR/ca-bundle.pem (the public CAs plus this issuer's own), and link each person
with `external_id` `oidc:SUB`. Needs PyJWT and cryptography, which the server installs.
"""

import argparse
import datetime
import ipaddress
import json
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from jwt.algorithms import RSAAlgorithm

CLIENT_ID = "weirkey-dev"
KID = "dev"


def _write(path: Path, data: bytes) -> None:
    path.touch(mode=0o600)
    path.write_bytes(data)


def _pem(key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _cert(
    subject: str,
    key: ec.EllipticCurvePrivateKey,
    issuer: x509.Certificate | None,
    issuer_key: ec.EllipticCurvePrivateKey,
) -> x509.Certificate:
    now = datetime.datetime.now(datetime.UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)])
    ca = issuer is None
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name if ca else issuer.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
    )
    if ca:
        builder = builder.add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
    else:
        builder = builder.add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        ).add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    return builder.sign(issuer_key, hashes.SHA256())


def setup(directory: Path, port: int) -> None:
    """A new CA, TLS certificate and signing key, so no two runs trust each other's tokens."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _cert("weirkey dev-oidc CA", ca_key, None, ca_key)
    tls_key = ec.generate_private_key(ec.SECP256R1())
    tls = _cert("localhost", tls_key, ca, ca_key)
    ca_pem = ca.public_bytes(serialization.Encoding.PEM)
    _write(directory / "tls-key.pem", _pem(tls_key))
    _write(directory / "tls.pem", tls.public_bytes(serialization.Encoding.PEM))
    try:
        import certifi  # noqa: PLC0415

        public = Path(certifi.where()).read_bytes()
    except ImportError:
        public = b""
    _write(directory / "ca-bundle.pem", public + b"\n" + ca_pem)
    _write(directory / "signing-key.pem", _pem(rsa.generate_private_key(65537, 2048)))
    _write(directory / "issuer", f"https://localhost:{port}".encode())


def _signing_key(directory: Path) -> rsa.RSAPrivateKey:
    key = serialization.load_pem_private_key((directory / "signing-key.pem").read_bytes(), None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise SystemExit(f"{directory}/signing-key.pem is not an RSA key")
    return key


def token(directory: Path, sub: str) -> str:
    now = int(time.time())
    claims = {
        "iss": (directory / "issuer").read_text(),
        "sub": sub,
        "aud": CLIENT_ID,
        "iat": now,
        "exp": now + 3600,
    }
    return jwt.encode(claims, _signing_key(directory), algorithm="RS256", headers={"kid": KID})


def serve(directory: Path, port: int) -> None:
    setup(directory, port)
    issuer = (directory / "issuer").read_text()
    jwk = json.loads(RSAAlgorithm.to_jwk(_signing_key(directory).public_key()))
    documents = {
        "/.well-known/openid-configuration": {
            "issuer": issuer,
            "jwks_uri": f"{issuer}/keys",
            "id_token_signing_alg_values_supported": ["RS256"],
        },
        "/keys": {"keys": [jwk | {"kid": KID, "alg": "RS256", "use": "sig"}]},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            doc = documents.get(self.path)
            body = json.dumps(doc).encode() if doc else b"{}"
            self.send_response(200 if doc else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(directory / "tls.pem", directory / "tls-key.pem")
    httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
    print(f"dev-oidc: serving {issuer}", file=sys.stderr, flush=True)
    httpd.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    serving = commands.add_parser("serve", help="create keys in DIR and serve the issuer")
    serving.add_argument("dir", type=Path)
    serving.add_argument("--port", type=int, default=8443)
    minting = commands.add_parser("token", help="print an ID token for SUB")
    minting.add_argument("dir", type=Path)
    minting.add_argument("sub")
    args = parser.parse_args()
    if args.command == "serve":
        serve(args.dir, args.port)
    else:
        print(token(args.dir, args.sub))


if __name__ == "__main__":
    main()
