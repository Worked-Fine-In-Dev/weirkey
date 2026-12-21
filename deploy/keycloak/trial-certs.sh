#!/usr/bin/env bash
# Make a CA and a localhost TLS certificate for the trial Keycloak in DIR (default: trial).
# Keycloak reads DIR/tls.pem and DIR/tls.key; Weirkey and the CLI trust DIR/ca.pem. The CA's
# key is deleted once it has signed, so it can't sign anything else.
set -euo pipefail
dir=${1:-trial}
mkdir -p "$dir"
cat >"$dir/openssl.cnf" <<'CNF'
[req]
distinguished_name = dn
prompt = no
[dn]
[ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign
subjectKeyIdentifier = hash
[tls]
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost
authorityKeyIdentifier = keyid
CNF
ec=(-newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -config "$dir/openssl.cnf")
openssl req -x509 "${ec[@]}" -extensions ca -set_serial "0x$(openssl rand -hex 16)" -days 30 -subj "/CN=Weirkey trial CA" \
  -keyout "$dir/ca.key" -out "$dir/ca.pem" 2>/dev/null
openssl req "${ec[@]}" -subj /CN=localhost -keyout "$dir/tls.key" -out "$dir/tls.csr" 2>/dev/null
openssl x509 -req -in "$dir/tls.csr" -CA "$dir/ca.pem" -CAkey "$dir/ca.key" \
  -extfile "$dir/openssl.cnf" -extensions tls -set_serial "0x$(openssl rand -hex 16)" -days 30 -out "$dir/tls.pem" 2>/dev/null
rm "$dir/tls.csr" "$dir/ca.key" "$dir/openssl.cnf"
chmod 644 "$dir/tls.key"   # Keycloak runs as another user; the key only serves localhost
