#!/usr/bin/env bash
# Adds the benchmark's addresses to the loopback interface (or removes them with --remove). They're in 198.18.0.0/15, the
# range reserved for benchmarking (RFC 2544), because Firefox's IP protection never proxies loopback or private (RFC 1918)
# addresses. Traffic between them still goes over loopback, exactly like 127.0.0.1. Needs root (uses sudo), and doesn't
# survive a reboot.
#
#   198.18.1.1   Firefox side: the driver serves the test page here
#   198.18.1.2   connect-proxy
#   198.18.2.2   speedtest-server
set -euo pipefail
addrs=(198.18.1.1 198.18.1.2 198.18.2.2)
sudo=(); [ "$(id -u)" = 0 ] || sudo=(sudo)
for a in "${addrs[@]}"; do
    present=0; ip -4 -o addr show dev lo | grep -q " $a/32 " && present=1
    if [ "${1:-}" = --remove ]; then
        [ "$present" = 0 ] || "${sudo[@]}" ip addr del "$a/32" dev lo
    elif [ "$present" = 0 ]; then
        "${sudo[@]}" ip addr add "$a/32" dev lo
    fi
done
ip -4 -br addr show dev lo
