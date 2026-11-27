# Protocol tests

Tests for the speed test server and the proxy ([../server](../server)) that use command-line clients instead of a browser. Requirements: curl, Go and Node/npm.

With both programs running (`server/scripts/run-all.sh`), from the repo root:

```sh
make test        # abridged speed test sequences (a few seconds); builds the clients into tests/build/ first
make test-full   # the client's full default sequence, up to 250 MB downloads and 50 MB uploads (about 2 minutes)
```

`make -C tests test` works too. `tests/run-tests.sh` covers:

| client | origin protocol | proxy |
|---|---|---|
| curl (`tests/curl-speedtest.sh`): replays the client's request sequence on one connection and checks every status and size | HTTP/1.1, HTTP/2 | none; CONNECT over HTTP/1.1 and over HTTP/2 |
| Go (`tests/h3client`, quic-go): the same sequence | HTTP/3 | none; CONNECT-UDP over HTTP/3 with HTTP Datagrams (masque-go) |
| the real `@cloudflare/speedtest` client under Node (`tests/node-speedtest/run.mjs`) | HTTP/1.1, HTTP/2 | none; CONNECT over HTTP/1.1 |
| negative tests | | CONNECT and CONNECT-UDP to non-allowlisted destinations are refused (403); CONNECT-UDP with capsules is refused |

The Fedora curl in use has no HTTP/3 support, so HTTP/3 is covered by the Go client.

`tests/bench-h3-proxy.sh [BYTES] [RUNS]` measures HTTP/3 download throughput direct and through the proxy (HTTP Datagrams),
together with the proxy's and server's CPU usage and kernel UDP receive-buffer drops. Through the proxy, a single Go
client tops out at roughly 400 Mbit/s with datagrams. The limit is the client (per-packet syscalls and goroutine handoffs in
quic-go/masque-go), not the proxy: 8 parallel clients reach about 1.6 Gbit/s at about 70% of the proxy's core, with no drops.

Known quirk: Node's HTTP/2 client resets new streams with `ENHANCE_YOUR_CALM` while a large upload (≥ 25 MB) is queued on the same
session. That breaks the loaded-latency probes in the full sequence, so the Node HTTP/2 run is always abridged. The server reports
no errors, and curl multiplexing the same pattern over HTTP/2 works.

## Implementation notes

- The Go client's `-capsules` and `-raw-datagrams` modes use quic-go's HTTP/3 layer directly instead of masque-go.
  `-capsules` exercises the refusal. `-raw-datagrams` sends the CONNECT-UDP request in a way that sometimes beats the client's
  SETTINGS (about 4% of runs here), which exercises the `undecided` path.
