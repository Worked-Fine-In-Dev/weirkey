#!/usr/bin/env bash
# Make a CA and a localhost TLS certificate for the trial Keycloak in DIR (default: trial).
# Keycloak reads DIR/tls.pem and DIR/tls.key. Weirkey and the CLI trust DIR/ca-bundle.pem: the
# public roots plus DIR/ca.pem, so HTTPS to anything else still verifies. The CA's key is
# deleted once it has signed, so it can't sign anything else.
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
roots=$(python3 -m certifi 2>/dev/null) || roots=
for candidate in "$roots" /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/cert.pem; do
  if [[ -n $candidate && -s $candidate ]]; then cat "$candidate" "$dir/ca.pem" >"$dir/ca-bundle.pem" && break; fi
done
[[ -s $dir/ca-bundle.pem ]] || { echo "no public CA bundle found to add the trial CA to" >&2; exit 1; }
chmod 644 "$dir/tls.key"   # Keycloak runs as another user; the key only serves localhost
