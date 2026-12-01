#!/usr/bin/env bash
# Starts the speed test server and the proxy, each pinned to a different idle CPU (on different physical cores), logging to
# stdout and logs/*.log. Ctrl-C stops both.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
mkdir -p logs
mapfile -t cpus < <(scripts/pick-cpus.sh 2)
echo "speedtest-server on CPU ${cpus[0]}, connect-proxy on CPU ${cpus[1]}"
trap 'kill $(jobs -p) 2>/dev/null; wait' EXIT INT TERM
CPU="${cpus[0]}" scripts/run-speedtest-server.sh > >(tee logs/speedtest-server.log) 2>&1 &
CPU="${cpus[1]}" scripts/run-connect-proxy.sh > >(tee logs/connect-proxy.log) 2>&1 &
wait
