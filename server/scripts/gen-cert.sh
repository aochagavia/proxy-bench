#!/usr/bin/env bash
# Generates a self-signed ECDSA P-256 certificate for one program: certs/NAME.{crt,key}, valid for the address the program
# listens on (see ../netsim).
set -euo pipefail
name="${1:?usage: $0 NAME}"
dir="$(cd "$(dirname "$0")/.." && pwd)/certs"
mkdir -p "$dir"
case "$name" in
    speedtest-server) san="IP:198.18.2.2" ;;
    connect-proxy) san="IP:198.18.1.2" ;;
    *) echo "unknown program: $name (expected speedtest-server or connect-proxy)" >&2; exit 1 ;;
esac
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 \
    -subj "/CN=$name (proxy-bench self-signed)" \
    -addext "subjectAltName=$san" \
    -addext "basicConstraints=critical,CA:FALSE" \
    -addext "keyUsage=critical,digitalSignature" \
    -addext "extendedKeyUsage=serverAuth" \
    -keyout "$dir/$name.key" -out "$dir/$name.crt" 2>/dev/null
chmod 600 "$dir/$name.key"
echo "generated $dir/$name.crt ($san)"
