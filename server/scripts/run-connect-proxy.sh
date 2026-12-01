#!/usr/bin/env bash
# Runs the CONNECT / CONNECT-UDP proxy on an idle CPU (or $CPU).
prog=connect-proxy other=speedtest-server netns=pb-proxy
source "$(dirname "$0")/_run-common.sh"
exec "${in_netns[@]}" "build/$prog" --cert certs/connect-proxy.crt --key certs/connect-proxy.key --cpu "$CPU"
