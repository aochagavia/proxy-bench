#!/usr/bin/env bash
# Runs the whole test matrix against an already running speedtest-server (198.18.2.2:8443) and connect-proxy (198.18.1.2:4433), e.g. started with
# server/scripts/run-all.sh. Pass --full to run the complete (long) speed test sequences instead of abridged ones.
set -uo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
quick=--quick
[ "${1:-}" = --full ] && quick=""

proxy=https://198.18.1.2:4433
results=()
run() {
    local name="$1"; shift
    echo; echo "=== $name"
    if "$@"; then results+=("PASS  $name"); else results+=("FAIL  $name"); fi
}
expect_fail() { ! "$@"; }

# --- no proxy
run "curl HTTP/2, no proxy" tests/curl-speedtest.sh $quick
run "Go HTTP/3, no proxy" tests/build/h3client $quick

# --- HTTP CONNECT
run "curl HTTP/2 via CONNECT over HTTP/2" tests/curl-speedtest.sh --proxy "$proxy" $quick

# --- CONNECT-UDP
run "Go HTTP/3 via CONNECT-UDP over HTTP/3, HTTP Datagrams" tests/build/h3client -proxy "$proxy" $quick
run "CONNECT-UDP over HTTP/3 without HTTP Datagrams (capsules) is refused" \
    expect_fail tests/build/h3client -proxy "$proxy" -capsules -get 0

# --- HTTP/1.1 is not supported: the TLS handshake fails unless the client offers h2 (or h3) via ALPN
run "HTTP/1.1 to the server is refused" \
    expect_fail curl -sS -o /dev/null --http1.1 --cacert server/certs/speedtest-server.crt "https://198.18.2.2:8443/__down?bytes=0"
run "TLS without ALPN to the server is refused" \
    expect_fail curl -sS -o /dev/null --no-alpn --cacert server/certs/speedtest-server.crt "https://198.18.2.2:8443/__down?bytes=0"
run "CONNECT over HTTP/1.1 to the proxy is refused" \
    expect_fail curl -sS -o /dev/null --proxy "$proxy" --proxy-cacert server/certs/connect-proxy.crt \
    --cacert server/certs/speedtest-server.crt "https://198.18.2.2:8443/__down?bytes=0"

# --- allowlist
run "CONNECT to a destination that is not allowlisted is refused" \
    expect_fail curl -sS --fail -o /dev/null --proxy "$proxy" --proxy-cacert server/certs/connect-proxy.crt --proxy-http2 \
    -k https://198.18.2.2:8444/
# (localhost resolves from /etc/hosts, so this needs no DNS, which the proxy doesn't have in its netsim namespace)
run "CONNECT to a hostname resolving to a non-allowlisted address is refused" \
    expect_fail curl -sS --fail -o /dev/null --proxy "$proxy" --proxy-cacert server/certs/connect-proxy.crt --proxy-http2 \
    -k https://localhost:8443/
run "CONNECT-UDP to a destination that is not allowlisted is refused" \
    expect_fail tests/build/h3client -proxy "$proxy" -origin https://198.18.2.2:8444 -get 0

echo; echo "=== summary"
printf '%s\n' "${results[@]}"
! printf '%s\n' "${results[@]}" | grep -q '^FAIL'
