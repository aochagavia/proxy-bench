# proxy-bench

_Important: this is mostly vibe-coded for my own use. You have been warned._

A speed test server and a MASQUE-style forward proxy for benchmarking Firefox's built-in VPN. Both are built on
[h2o](https://github.com/h2o/h2o) (as `libh2o`) and speak HTTPS only, each with its own self-signed certificate.

- **`speedtest-server`** mimics the parts of `speed.cloudflare.com` that the
  [`@cloudflare/speedtest`](https://www.npmjs.com/package/@cloudflare/speedtest) client uses, over HTTP/1.1, HTTP/2 and HTTP/3:
  - `GET /__down?bytes=N` returns N bytes of `0`s. The client also uses it with `bytes=0` for latency probes.
  - `POST /__up?bytes=N` streams the request body and discards it.
  - `POST /__results` accepts the final results the client posts.
  - API responses carry the relevant headers for the client: CORS, `Timing-Allow-Origin` and
    `Server-Timing: cfRequestDuration;dur=…`.
  - `--docroot www` serves `www/index.html`, a page that runs the real client against the server, for browser runs. Static files carry
    `Access-Control-Allow-Origin: *`, so pages on other origins can import `www/speedtest.js`.
- **`connect-proxy`** handles tunnels only:
  - HTTP CONNECT (TCP) over HTTP/1.1, HTTP/2 and HTTP/3.
  - CONNECT-UDP (RFC 9298, `/.well-known/masque/udp/{host}/{port}/`) over HTTP/3, with UDP payloads carried as HTTP Datagrams
    (RFC 9297). The capsule fallback is deliberately not supported.
  - Destinations are restricted by an allowlist that is checked against resolved IP addresses. By default it only allows the
    speed test server: `127.0.0.1:8443` and `[::1]:8443`.

Each program runs one event-loop thread, pinned to a single CPU.

## Build

Requirements: a C compiler, cmake, OpenSSL and zlib/zstd development headers, plus Go and Node/npm for the test clients.

```sh
make          # clones h2o at a pinned commit, applies patches/, builds both programs, the Go test client,
              # generates certs/ and downloads the npm speedtest client into www/
```

## Run

```sh
scripts/run-all.sh
```

This starts both programs. It picks the two least-busy CPUs on different physical cores, pins one program to each, and logs to stdout and to `logs/{speedtest-server,connect-proxy}.log`.

- `SERVER_CPU=…` / `PROXY_CPU=…` choose the CPUs explicitly.
- `SERVER_ARGS=…` / `PROXY_ARGS=…` pass extra options (see `--help` on either binary).
- `scripts/run-speedtest-server.sh` and `scripts/run-connect-proxy.sh` start one program each. They avoid the core used by the
  other one if it is already running.
- `scripts/pick-cpus.sh N` prints the N least-busy CPUs.

Defaults:

| | address | certificate |
|---|---|---|
| speed test server | `https://localhost:8443` (TCP + UDP, `127.0.0.1` and `[::1]`) | `certs/speedtest-server.crt` |
| proxy | `https://localhost:4433` (TCP + UDP, `127.0.0.1` and `[::1]`) | `certs/connect-proxy.crt` |

Useful options:

- `--listen HOST:PORT` (repeatable) changes the listen addresses.
- On the proxy, `--allow ADDR[/MASK]:PORT[-PORT]` (repeatable) replaces the allowlist.
- On the server, `--alt-svc` advertises HTTP/3 via `Alt-Svc`.
- `--quic-initial-udp-payload N` sets the size of the QUIC packets sent, which quicly only raises to the size of the client's
  Initial packets (it does no path MTU discovery). The proxy defaults to 1452 bytes instead of quicly's 1280.
- To use other hostnames or IPs, regenerate the certificates, e.g.
  `EXTRA_SANS="DNS:speedtest.test,IP:10.0.0.2" scripts/gen-cert.sh speedtest-server`.

Debug switches (environment variables): `BENCH_NO_GSO=1` disables UDP GSO for HTTP/3, and `BENCH_NO_FUSION=1` uses OpenSSL's
AES-GCM instead of picotls' faster "fusion" engine for QUIC.

## Logs

The proxy logs the moment each tunnel is established, then a request line and a `tunnel-closed` line when it ends:

```
… [connect-proxy] tunnel-established conn=5 client=[::1]:46828 HTTP/2 CONNECT target=localhost:8443 setup_ms=0.704 proxy_status="h2o; next-hop="::1""
… [connect-proxy] tunnel-established conn=1 client=127.0.0.1:58454 HTTP/3 CONNECT-UDP target=/.well-known/masque/udp/localhost/8443/ udp_payload=datagrams setup_ms=1.593 …
… [connect-proxy] request HTTP/3 127.0.0.1 "CONNECT localhost:4433 /.well-known/masque/udp/localhost/8443/" status=200 req_body=0 resp_body=0 …
… [connect-proxy] tunnel-closed conn=1 … duration_s=1.139 datagrams_in=27926 (21173692 bytes) datagrams_out=25538 (20902157 bytes)
```

- `udp_payload=datagrams` confirms the tunnel uses HTTP Datagrams. If the client's CONNECT-UDP request arrived before its
  HTTP/3 SETTINGS, the line says `udp_payload=undecided` instead. A `tunnel-udp-payload … udp_payload=datagrams` line follows
  once h2o has decided. If the SETTINGS show no datagram support, the tunnel is closed right away, since capsules are not
  supported.
- On close, `datagrams_in/out` count the HTTP Datagrams exchanged in each direction.
- Refused CONNECT-UDP requests are logged as `tunnel-refused … reason="…"`, followed by a request line with `status=400`.
- Requests refused by the allowlist show up as `status=403` with `destination_ip_prohibited`.

The server logs one line per request when it completes, including the HTTP version:

```
… [speedtest-server] request HTTP/3 127.0.0.1 "GET /__down?bytes=100000000&measId=h3client" status=200 req_body=0 resp_body=100000000 duration=0.385
```

## Tests

With both programs running (`scripts/run-all.sh`):

```sh
make test        # abridged speed test sequences (a few seconds)
make test-full   # the client's full default sequence, up to 250 MB downloads and 50 MB uploads (about 2 minutes)
```

`tests/run-tests.sh` covers:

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

- `src/common.c` holds the plumbing that h2o's standalone server normally provides. It sets up TLS over TCP (OpenSSL, ALPN h2 and
  http/1.1) and QUIC (picotls with the fusion AES-GCM engine, ALPN h3). It also provides a QUIC CID encryptor, a resumption-token
  generator (h2o's HTTP/3 server sends NEW_TOKEN frames and crashes without one), the listeners, CPU pinning and logging.
- The proxy uses h2o's own CONNECT / CONNECT-UDP handlers and ACL unchanged. To log the moment a tunnel is established without
  patching h2o, it registers a small "observer" handler in front of them. That handler inserts a pass-through output stream into
  the request, so it sees the 2xx response being submitted. h2o skips response filters for tunnels, so a regular filter would not
  work. The same hook wraps the HTTP Datagram callbacks to count datagrams.
- `patches/h2o-01-connect-eyeballs-timer.patch` fixes an h2o assertion failure that kills the proxy. It triggers when a TCP connect to
  one address of a multi-address destination fails while the happy-eyeballs timer is pending, e.g. `localhost` resolving to `::1`
  when nothing listens there.
- `patches/h2o-02-connect-udp-throughput.patch` speeds up CONNECT-UDP with HTTP Datagrams. Without it, h2o reads one packet from
  the origin per event-loop wakeup, and the origin-facing socket keeps the default ~208 KB receive buffer. Bursts from the origin
  then overflow that buffer, and the end-to-end QUIC connection sees the drops as loss. The patch enlarges the socket buffers to
  4 MB (capped by `net.core.{r,w}mem_max`) and drains up to 16 packets per wakeup, so they go out together with GSO. To make that
  safe, it raises quicly's DATAGRAM send queue from 10 to 64 entries; quicly silently drops payloads beyond that queue. This
  halved the proxy's CPU per byte and removed the drops.
- `patches/h2o-03-connect-udp-datagrams-only.patch` removes the capsule fallback:
  - It adds `h2o_http3_server_peer_supports_datagrams()`, which the proxy uses to refuse non-datagram CONNECT-UDP before the
    tunnel is established.
  - In h2o's CONNECT-UDP handler, it refuses capsules sent by the client (resetting the stream) and closes the tunnel instead of
    falling back to capsules. That covers requests that arrive before the client's SETTINGS.
- The Go client's `-capsules` and `-raw-datagrams` modes use quic-go's HTTP/3 layer directly instead of masque-go.
  `-capsules` exercises the refusal. `-raw-datagrams` sends the CONNECT-UDP request in a way that sometimes beats the client's
  SETTINGS (about 4% of runs here), which exercises the `undecided` path.

## License

Licensed under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE))
- MIT License ([LICENSE-MIT](LICENSE-MIT))

at your option.
