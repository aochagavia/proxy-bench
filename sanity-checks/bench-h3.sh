#!/usr/bin/env bash
# Measures HTTP/3 throughput outside Firefox with the Go client (h3client), direct and through the CONNECT-UDP proxy (HTTP
# Datagrams), along with the proxy's and server's CPU usage and kernel UDP receive-buffer drops.
#
# Usage: sanity-checks/bench-h3.sh [-d down|up|both] [-b BYTES] [-r RUNS] [-p PARALLEL]
#   -d  direction (default: both)
#   -b  bytes per transfer and per client (default: 100000000 down, 50000000 up)
#   -r  runs per mode and direction (default: 3)
#   -p  number of concurrent clients, each with its own connection (default: 1). A single Go client is CPU-bound well below
#       what the proxy can carry, so use several to push the proxy itself.
set -euo pipefail
cd "$(dirname "$0")/.."

direction=both bytes="" runs=3 parallel=1
while getopts "d:b:r:p:" opt; do
    case $opt in
        d) direction=$OPTARG ;;
        b) bytes=$OPTARG ;;
        r) runs=$OPTARG ;;
        p) parallel=$OPTARG ;;
        *) sed -n '5,10p' "$0"; exit 2 ;;
    esac
done
case $direction in both) directions=(down up) ;; down | up) directions=("$direction") ;; *) echo "bad -d"; exit 2 ;; esac

client=sanity-checks/build/h3client
[[ -x $client ]] || { echo "$client not found, run 'make -C sanity-checks' first"; exit 1; }
PP=$(pgrep -f '^build/connect-proxy') || { echo "connect-proxy not running (server/scripts/run-all.sh)"; exit 1; }
SP=$(pgrep -f '^build/speedtest-server') || { echo "speedtest-server not running (server/scripts/run-all.sh)"; exit 1; }

cpu() { awk '{print $14+$15}' "/proc/$1/stat"; }
# UDP receive-buffer drops, summed over the network namespaces of the client (this shell), the proxy and the server
drops() {
    local d=0 pid
    for pid in $(for p in $$ "$PP" "$SP"; do echo "$(readlink "/proc/$p/ns/net") $p"; done | sort -u -k1,1 | cut -d' ' -f2); do
        d=$((d + $(awk '/^Udp: [0-9]/{v4=$6} /^Udp6RcvbufErrors/{v6=$2} END{print v4 + v6}' \
            "/proc/$pid/net/snmp" "/proc/$pid/net/snmp6")))
    done
    echo "$d"
}

echo "clients=$parallel  $(netsim/netsim.py status 2>/dev/null | head -n 1 || echo 'netsim: unknown')"
for dir in "${directions[@]}"; do
    n=${bytes:-$([[ $dir == down ]] && echo 100000000 || echo 50000000)}
    flag=$([[ $dir == down ]] && echo -get || echo -post)
    for mode in direct proxy; do
        case $mode in direct) args=() ;; proxy) args=(-proxy https://198.18.1.2:4433) ;; esac
        for ((i = 1; i <= runs; i++)); do
            d0=$(drops) p0=$(cpu "$PP") s0=$(cpu "$SP") t0=$(date +%s%N)
            failed=0
            for ((c = 0; c < parallel; c++)); do
                "$client" "${args[@]}" "$flag" "$n" >/dev/null 2>&1 &
            done
            for job in $(jobs -p); do wait "$job" || failed=$((failed + 1)); done
            t1=$(date +%s%N) p1=$(cpu "$PP") s1=$(cpu "$SP") d1=$(drops)
            # wall time includes connection setup (and the tunnel's, through the proxy), like the old bench did
            awk -v dir=$dir -v m=$mode -v b=$((n * parallel)) -v ns=$((t1 - t0)) -v p=$((p1 - p0)) -v s=$((s1 - s0)) \
                -v d=$((d1 - d0)) -v f=$failed 'BEGIN {
                w = ns / 1e9; printf "%-4s %-6s %7.0f Mbit/s  proxy_cpu=%3.0f%%  server_cpu=%3.0f%%  udp_rcvbuf_drops=%d%s\n",
                    dir, m, b * 8 / w / 1e6, p / w, s / w, d, (f ? sprintf("  (%d clients failed)", f) : "") }'
        done
    done
done
