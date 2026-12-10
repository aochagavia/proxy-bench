#!/usr/bin/env bash
# Starts the speed test server and the proxy, each pinned to a different idle CPU (on different physical cores), logging to
# stdout and logs/*.log. Ctrl-C stops both.
#
# Refuses to start if the h2o checkout has changes that patches/ does not account for (see scripts/check-h2o-checkout.sh), as
# the results would then not be reproducible from the repository. Pass --allow-unpatched to run anyway.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

allow_unpatched=0
for arg in "$@"; do
    case "$arg" in
        --allow-unpatched) allow_unpatched=1 ;;
        *) echo "usage: $0 [--allow-unpatched]" >&2; exit 2 ;;
    esac
done

if ! scripts/check-h2o-checkout.sh; then
    if [ "$allow_unpatched" = 1 ]; then
        echo "warning: running anyway (--allow-unpatched)" >&2
    else
        echo "Pass --allow-unpatched to run anyway." >&2
        exit 1
    fi
fi

mkdir -p logs
mapfile -t cpus < <(scripts/pick-cpus.sh 2)
echo "speedtest-server on CPU ${cpus[0]}, connect-proxy on CPU ${cpus[1]}"
trap 'kill $(jobs -p) 2>/dev/null; wait' EXIT INT TERM
CPU="${cpus[0]}" scripts/run-speedtest-server.sh > >(tee logs/speedtest-server.log) 2>&1 &
CPU="${cpus[1]}" scripts/run-connect-proxy.sh > >(tee logs/connect-proxy.log) 2>&1 &
wait
