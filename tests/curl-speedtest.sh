#!/usr/bin/env bash
# Replays the request sequence of the @cloudflare/speedtest client with curl, reusing one connection like a browser does.
#
#   tests/curl-speedtest.sh [--http1.1|--http2] [--proxy https://localhost:4433 [--proxy-http2]] [--quick]
#
# Checks that every response is a 200 with the expected body size, and prints per-request timings.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

origin="${ORIGIN:-https://localhost:8443}"
http=--http2 proxy=() quick=0
while [ $# -gt 0 ]; do
    case "$1" in
        --http1.1|--http2) http="$1" ;;
        --proxy) proxy+=(--proxy "$2" --proxy-cacert server/certs/connect-proxy.crt); shift ;;
        --proxy-http2) proxy+=(--proxy-http2) ;;
        --quick) quick=1 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

if [ "$quick" = 1 ]; then
    steps=("latency 0 5" "down 100000 2" "up 100000 2" "down 10000000 2" "up 10000000 2")
else # default measurement sequence of @cloudflare/speedtest 1.x
    steps=("latency 0 20" "down 100000 10" "down 1000000 8" "up 100000 8" "up 1000000 6" "down 10000000 6" "up 10000000 4"
           "down 25000000 4" "up 25000000 4" "down 100000000 3" "up 50000000 3" "down 250000000 2")
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# one curl invocation, one URL group per request (--next keeps the connection, unlike separate invocations)
args=() expect=()
fmt='%{http_code} %{size_download} %{size_upload} %{time_starttransfer} %{time_total} %{http_version} %{num_connects}\n'
for step in "${steps[@]}"; do
    read -r kind bytes count <<<"$step"
    for ((i = 0; i < count; i++)); do
        [ ${#args[@]} -gt 0 ] && args+=(--next)
        args+=(-sS "$http" --cacert server/certs/speedtest-server.crt "${proxy[@]}" -o /dev/null -w "$kind $bytes $fmt")
        case "$kind" in
            latency) args+=("$origin/__down?during=idle&bytes=0") ;;
            down) args+=("$origin/__down?bytes=$bytes") ;;
            up)
                [ -f "$tmp/$bytes" ] || head -c "$bytes" /dev/zero | tr '\0' 0 >"$tmp/$bytes"
                args+=(-H "Content-Type: text/plain;charset=UTF-8" --data-binary "@$tmp/$bytes" "$origin/__up?bytes=$bytes") ;;
        esac
        expect+=("$kind $bytes")
    done
done

echo "curl $http ${proxy[*]:-(no proxy)} -> $origin (${#expect[@]} requests)"
fail=0 n=0 conns=0
while read -r kind bytes code down up ttfb total version nconn; do
    n=$((n + 1)) conns=$((conns + nconn))
    ok=1
    [ "$code" = 200 ] || ok=0
    case "$kind" in
        latency) [ "$down" = 0 ] || ok=0 ;;
        down) [ "$down" = "$bytes" ] || ok=0 ;;
        up) [ "$up" = "$bytes" ] || ok=0 ;;
    esac
    rate=$(awk -v k="$kind" -v d="$down" -v u="$up" -v t="$total" -v s="$ttfb" 'BEGIN {
        b = (k == "up") ? u : d; tt = (k == "down") ? t - s : t;
        if (k == "latency") printf "ttfb %.2f ms", s * 1000; else printf "%.0f Mbit/s", (tt > 0 ? b * 8 / tt / 1e6 : 0) }')
    printf '  %-7s %10s  HTTP/%-3s status=%s  %s%s\n' "$kind" "$bytes" "$version" "$code" "$rate" "$([ $ok = 1 ] || echo '  <-- FAILED')"
    [ $ok = 1 ] || fail=1
done < <(curl "${args[@]}" || echo "curl failed with exit code $?" >&2)

[ "$n" = "${#expect[@]}" ] || { echo "only $n of ${#expect[@]} requests completed" >&2; fail=1; }
echo "connections opened: $conns"
[ $fail = 0 ] && echo "OK" || { echo "FAILED"; exit 1; }
