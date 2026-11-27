#!/usr/bin/env bash
# Starts the speed test server and the proxy, each pinned to a different idle CPU (on different physical cores), logging to
# stdout and logs/*.log. Ctrl-C stops both. Override the CPUs with SERVER_CPU / PROXY_CPU; pass extra arguments with
# SERVER_ARGS / PROXY_ARGS.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
mkdir -p logs
if [ -z "${SERVER_CPU:-}" ] || [ -z "${PROXY_CPU:-}" ]; then
    mapfile -t cpus < <(EXCLUDE_CPUS="${SERVER_CPU:-} ${PROXY_CPU:-}" scripts/pick-cpus.sh 2)
    SERVER_CPU="${SERVER_CPU:-${cpus[0]}}"
    PROXY_CPU="${PROXY_CPU:-${cpus[1]}}"
fi
echo "speedtest-server on CPU $SERVER_CPU, connect-proxy on CPU $PROXY_CPU"
trap 'kill $(jobs -p) 2>/dev/null; wait' EXIT INT TERM
# shellcheck disable=SC2086
CPU="$SERVER_CPU" BENCH_H3_INCREMENTAL=1 scripts/run-speedtest-server.sh ${SERVER_ARGS:-} > >(tee logs/speedtest-server.log) 2>&1 &
# shellcheck disable=SC2086
env -u BENCH_H3_INCREMENTAL CPU="$PROXY_CPU" scripts/run-connect-proxy.sh ${PROXY_ARGS:-} > >(tee logs/connect-proxy.log) 2>&1 &
wait
