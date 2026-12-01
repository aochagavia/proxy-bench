#!/usr/bin/env bash
# Runs the speed test server on an idle CPU (or $CPU). Extra arguments are passed through, e.g. --listen 0.0.0.0:8443 --alt-svc
prog=speedtest-server other=connect-proxy netns=pb-server
source "$(dirname "$0")/_run-common.sh"
exec "${in_netns[@]}" "build/$prog" --cert certs/speedtest-server.crt --key certs/speedtest-server.key --docroot www --cpu "$CPU" "$@"
