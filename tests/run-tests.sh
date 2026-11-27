#!/usr/bin/env bash
# Runs the whole test matrix against an already running speedtest-server (:8443) and connect-proxy (:4433), e.g. started with
# server/scripts/run-all.sh. Pass --full to run the complete (long) speed test sequences instead of abridged ones.
set -uo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
quick=--quick nodequick=1
[ "${1:-}" = --full ] && quick="" nodequick=""

proxy=https://localhost:4433
cat server/certs/speedtest-server.crt server/certs/connect-proxy.crt >tests/build/all.crt
results=()
run() {
    local name="$1"; shift
    echo; echo "=== $name"
    if "$@"; then results+=("PASS  $name"); else results+=("FAIL  $name"); fi
}
expect_fail() { ! "$@"; }
expect_status() { local want="$1"; shift; local got; got="$("$@")"; echo "status $got (expected $want)"; [ "$got" = "$want" ]; }

# --- no proxy
run "curl HTTP/1.1, no proxy" tests/curl-speedtest.sh --http1.1 $quick
run "curl HTTP/2, no proxy" tests/curl-speedtest.sh --http2 $quick
run "Go HTTP/3, no proxy" tests/build/h3client $quick
if [ -d tests/node-speedtest/node_modules/undici ]; then
    run "@cloudflare/speedtest (Node, HTTP/1.1), no proxy" \
        env QUICK=$nodequick HTTP1=1 NODE_EXTRA_CA_CERTS=tests/build/all.crt node tests/node-speedtest/run.mjs
fi
# always abridged: Node's HTTP/2 client can't cope with the full sequence (see tests/node-speedtest/run.mjs)
run "@cloudflare/speedtest (Node, HTTP/2), no proxy, abridged" \
    env QUICK=1 NODE_EXTRA_CA_CERTS=tests/build/all.crt node tests/node-speedtest/run.mjs

# --- HTTP CONNECT
for p in "" --proxy-http2; do
    for h in --http1.1 --http2; do
        run "curl $h via CONNECT over $([ -n "$p" ] && echo HTTP/2 || echo HTTP/1.1)" tests/curl-speedtest.sh "$h" --proxy "$proxy" $p $quick
    done
done
if [ -d tests/node-speedtest/node_modules/undici ]; then
    run "@cloudflare/speedtest (Node, HTTP/1.1) via CONNECT over HTTP/1.1" \
        env QUICK=$nodequick PROXY=$proxy NODE_EXTRA_CA_CERTS=tests/build/all.crt node tests/node-speedtest/run.mjs
fi

# --- CONNECT-UDP
run "Go HTTP/3 via CONNECT-UDP over HTTP/3, HTTP Datagrams" tests/build/h3client -proxy "$proxy" $quick
run "CONNECT-UDP over HTTP/3 without HTTP Datagrams (capsules) is refused" \
    expect_fail tests/build/h3client -proxy "$proxy" -capsules -get 0
run "CONNECT-UDP over HTTP/1.1 (capsules only) is refused" \
    expect_status 400 curl -sS -o /dev/null -w '%{http_code}' --http1.1 --cacert server/certs/connect-proxy.crt \
    -H 'Connection: Upgrade' -H 'Upgrade: connect-udp' -H 'Capsule-Protocol: ?1' \
    "$proxy/.well-known/masque/udp/127.0.0.1/8443/"

# --- allowlist
run "CONNECT to a destination that is not allowlisted is refused" \
    expect_fail curl -sS --fail -o /dev/null --proxy "$proxy" --proxy-cacert server/certs/connect-proxy.crt -k https://127.0.0.1:8444/
run "CONNECT to a hostname resolving to a non-allowlisted address is refused" \
    expect_fail curl -sS --fail -o /dev/null --proxy "$proxy" --proxy-cacert server/certs/connect-proxy.crt --proxy-http2 \
    -k https://example.com/
run "CONNECT-UDP to a destination that is not allowlisted is refused" \
    expect_fail tests/build/h3client -proxy "$proxy" -origin https://127.0.0.1:8444 -get 0

echo; echo "=== summary"
printf '%s\n' "${results[@]}"
! printf '%s\n' "${results[@]}" | grep -q '^FAIL'
