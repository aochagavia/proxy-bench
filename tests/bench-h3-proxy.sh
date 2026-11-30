#!/usr/bin/env bash
# Measures HTTP/3 download throughput direct and through the CONNECT-UDP proxy (HTTP Datagrams), along with the proxy's
# CPU usage and kernel UDP receive-buffer drops. Usage: tests/bench-h3-proxy.sh [BYTES] [RUNS]
set -euo pipefail
cd "$(dirname "$0")/.."
bytes="${1:-200000000}" runs="${2:-3}"
PP=$(pgrep -f '^build/connect-proxy') SP=$(pgrep -f '^build/speedtest-server')
cpu() { awk '{print $14+$15}' "/proc/$1/stat"; }
drops() { awk '/^Udp: [0-9]/{d=$6} END{print d}' /proc/net/snmp | { read -r v4; v6=$(awk '/^Udp6RcvbufErrors/{print $2}' /proc/net/snmp6); echo $((v4 + v6)); }; }
for mode in direct datagrams; do
    case $mode in direct) args=();; datagrams) args=(-proxy https://198.18.1.2:4433);; esac
    for ((i = 1; i <= runs; i++)); do
        d0=$(drops) p0=$(cpu "$PP") s0=$(cpu "$SP") t0=$(date +%s%N)
        tests/build/h3client "${args[@]}" -get "$bytes" >/dev/null 2>&1 || echo "  (run failed)"
        t1=$(date +%s%N) p1=$(cpu "$PP") s1=$(cpu "$SP") d1=$(drops)
        awk -v m=$mode -v b="$bytes" -v ns=$((t1 - t0)) -v p=$((p1 - p0)) -v s=$((s1 - s0)) -v d=$((d1 - d0)) 'BEGIN {
            w = ns / 1e9; printf "%-9s %7.0f Mbit/s  proxy_cpu=%3.0f%%  server_cpu=%3.0f%%  udp_rcvbuf_drops=%d\n", m, b * 8 / w / 1e6, p / w, s / w, d }'
    done
done
