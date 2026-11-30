#!/usr/bin/env bash
# Generates a self-signed ECDSA P-256 certificate for one program: certs/NAME.{crt,key}
# Valid for the program's default address (see setup-addresses.sh), localhost, 127.0.0.1 and ::1, plus any extra SANs passed
# via EXTRA_SANS, e.g. "DNS:foo.test,IP:10.0.0.2".
set -euo pipefail
name="${1:?usage: $0 NAME}"
dir="$(cd "$(dirname "$0")/.." && pwd)/certs"
mkdir -p "$dir"
case "$name" in
    speedtest-server) own="IP:198.18.2.2," ;;
    connect-proxy) own="IP:198.18.1.2," ;;
    *) own="" ;;
esac
san="${own}DNS:localhost,IP:127.0.0.1,IP:::1${EXTRA_SANS:+,$EXTRA_SANS}"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 \
    -subj "/CN=$name (proxy-bench self-signed)" \
    -addext "subjectAltName=$san" \
    -addext "basicConstraints=critical,CA:FALSE" \
    -addext "keyUsage=critical,digitalSignature" \
    -addext "extendedKeyUsage=serverAuth" \
    -keyout "$dir/$name.key" -out "$dir/$name.crt" 2>/dev/null
chmod 600 "$dir/$name.key"
echo "generated $dir/$name.crt ($san)"
