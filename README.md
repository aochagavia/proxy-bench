# proxy-bench

_Important: this is mostly vibe-coded for my own use. You have been warned._

A setup for benchmarking Firefox's built-in VPN (IP protection) under controlled conditions: a self-hosted speed test server and
MASQUE proxy, and a driver that runs the [`@cloudflare/speedtest`](https://www.npmjs.com/package/@cloudflare/speedtest) client in
Firefox against them, directly and through the proxy over HTTP/2 CONNECT, HTTP/3 CONNECT and HTTP/3 CONNECT-UDP (MASQUE).

## Components

| directory | what | language |
|---|---|---|
| [`server/`](server) | `speedtest-server`, a stand-in for `speed.cloudflare.com`, and `connect-proxy`, a CONNECT / CONNECT-UDP proxy standing in for the IP-protection servers. Built on a patched h2o. | C |
| [`netsim/`](netsim) | The simulated network: network namespaces for the server and proxy, joined to Firefox by links with configurable delays (scenarios). | Python |
| [`tests/`](tests) | Protocol tests for the server and proxy, using curl and a Go HTTP/3 client. | shell, Go |
| [`firefox/`](firefox) | The Firefox driver (fireflare): runs the speed test in Firefox across five connection paths, saves the results as JSON under `firefox/results/` and renders a report. | Python |

Each directory has its own README with the details.

## Quick start

```sh
make                       # builds the server, the proxy and the test clients
netsim/netsim.py apply none  # the simulated network, here without delays (sudo; again after a reboot)
SERVER_ARGS="--alt-svc" \
  PROXY_ARGS="--allow 198.18.2.2:8443 --allow 198.18.1.1:8080" \
  server/scripts/run-all.sh   # in a separate terminal; Ctrl-C stops both programs
make test                  # protocol tests against the running programs
cd firefox && uv run main.py --matrix && uv run report.py   # the Firefox benchmark
```

`netsim/netsim.py apply realistic` (or any other scenario in [`netsim/scenarios/`](netsim/scenarios)) switches the delays
while everything keeps running. The `SERVER_ARGS` and `PROXY_ARGS` are what the Firefox runs need (see [`firefox/README.md`](firefox/README.md)). The protocol
tests pass with or without them. The Firefox benchmark runs an optimized Firefox built in a checkout next to
this repo (`../firefox`), using [`firefox/mozconfig.release`](firefox/mozconfig.release), or a try build with
`--try-build URL` (see the Firefox README). `--vpn` runs, which include most of the matrix, need a signed-in Firefox profile. That's a one-time setup, described in the Firefox README.

## License

Licensed under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE))
- MIT License ([LICENSE-MIT](LICENSE-MIT))

at your option.
