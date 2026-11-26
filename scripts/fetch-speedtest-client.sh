#!/usr/bin/env bash
# Downloads the @cloudflare/speedtest client from npm into www/ (served by speedtest-server --docroot www).
set -euo pipefail
version="${SPEEDTEST_VERSION:-1.17.0}"
root="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
(cd "$tmp" && npm pack --silent "@cloudflare/speedtest@$version" >/dev/null && tar xzf cloudflare-speedtest-*.tgz)
cp "$tmp/package/dist/speedtest.js" "$root/www/speedtest.js"
cp "$tmp/package/LICENSE" "$root/www/speedtest.LICENSE"
echo "installed @cloudflare/speedtest@$version into $root/www"
