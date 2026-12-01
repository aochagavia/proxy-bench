# shellcheck shell=bash
# Shared logic for run-speedtest-server.sh / run-connect-proxy.sh; expects $prog, $other and $netns to be set.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
[ -x "build/$prog" ] || { echo "build/$prog not found; run make first" >&2; exit 1; }

# CPU: $CPU if set, otherwise the least utilized CPU, avoiding the core the other program is pinned to (if it is running)
if [ -z "${CPU:-}" ]; then
    exclude=""
    for pid in $(pgrep -f "^build/$other( |$)" || true); do
        list="$(taskset -cp "$pid" 2>/dev/null | sed 's/.*: //')"
        case "$list" in *[,-]*) ;; *) exclude+="$list " ;; esac   # only single-CPU (pinned) affinities
    done
    CPU="$(EXCLUDE_CPUS="$exclude" scripts/pick-cpus.sh 1)"
    echo "picked CPU $CPU for $prog${exclude:+ (avoiding the core of CPU ${exclude% } used by $other)}" >&2
fi

# When netsim is up (../netsim), run in the program's namespace: as root to enter it, then as the calling user again.
# sudo resets the environment, so the BENCH_* switches are passed on explicitly.
in_netns=()
if [ -e "/run/netns/$netns" ]; then
    mapfile -t bench_env < <(env | grep '^BENCH_' || true)
    in_netns=(sudo ip netns exec "$netns" setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups
              env "${bench_env[@]}")
    echo "running $prog in network namespace $netns" >&2
fi
