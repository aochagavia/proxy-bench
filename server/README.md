# Speed test server and proxy

A speed test server and a MASQUE-style forward proxy for benchmarking Firefox's built-in VPN. Both are built on
[h2o](https://github.com/h2o/h2o) (as `libh2o`) and speak HTTPS only, each with its own self-signed certificate. HTTP/1.1 is not
supported: over TCP, the TLS handshake fails unless the client offers `h2` via ALPN.

- **`speedtest-server`** mimics the parts of `speed.cloudflare.com` that the
  [`@cloudflare/speedtest`](https://www.npmjs.com/package/@cloudflare/speedtest) client uses, over HTTP/2 and HTTP/3:
  - `GET /__down?bytes=N` returns N bytes of `0`s. The client also uses it with `bytes=0` for latency probes.
  - `POST /__up?bytes=N` streams the request body and discards it.
  - `POST /__results` accepts the final results the client posts.
  - API responses carry the relevant headers for the client: CORS, `Timing-Allow-Origin` and
    `Server-Timing: cfRequestDuration;dur=…`.
  - `--docroot www` serves [`www/index.html`](www/index.html), a page that runs the real client against the server, for browser runs. Static files carry
    `Access-Control-Allow-Origin: *`, so pages on other origins can import `www/speedtest.js`.
- **`connect-proxy`** handles tunnels only:
  - HTTP CONNECT (TCP) over HTTP/2 and HTTP/3.
  - CONNECT-UDP (RFC 9298, `/.well-known/masque/udp/{host}/{port}/`) over HTTP/3, with UDP payloads carried as HTTP Datagrams
    (RFC 9297). The capsule fallback is deliberately not supported.
  - Destinations are restricted by an allowlist that is checked against resolved IP addresses. By default it only allows the
    speed test server: `198.18.2.2:8443`.

Each program runs one event-loop thread, pinned to a single CPU.

The programs and scripts here are run from the repo root in the examples below, but work from any directory.

## Build

Requirements: a C compiler, cmake, OpenSSL and zlib/zstd development headers, and npm (to fetch the speed test client into `www/`).

```sh
make -C server   # clones h2o at a pinned commit, applies patches/, builds both programs into build/,
                 # generates certs/ and downloads the npm speedtest client into www/
```

`make` at the repo root does this too, and also builds the test clients (see [../tests](../tests)).

## Run

```sh
server/scripts/setup-addresses.sh   # once per boot, see below
server/scripts/run-all.sh
```

`setup-addresses.sh` adds the addresses the programs listen on by default to the loopback interface (with sudo):
`198.18.1.2` for the proxy, `198.18.2.2` for the speed test server and `198.18.1.1` for the Firefox driver's test page.
They're in 198.18.0.0/15, the range reserved for benchmarking (RFC 2544), because Firefox's IP protection never proxies
loopback or private addresses. Traffic between them still goes over loopback. `--remove` takes them away again.

`run-all.sh` starts both programs. It picks the two least-busy CPUs on different physical cores, pins one program to each, and logs to stdout and to `server/logs/{speedtest-server,connect-proxy}.log`.

- `SERVER_CPU=…` / `PROXY_CPU=…` choose the CPUs explicitly.
- `SERVER_ARGS=…` / `PROXY_ARGS=…` pass extra options (see `--help` on either binary).
- `server/scripts/run-speedtest-server.sh` and `server/scripts/run-connect-proxy.sh` start one program each. They avoid the core used by the
  other one if it is already running.
- `server/scripts/pick-cpus.sh N` prints the N least-busy CPUs.

Defaults:

| | address | certificate |
|---|---|---|
| speed test server | `https://198.18.2.2:8443` (TCP + UDP) | `certs/speedtest-server.crt` |
| proxy | `https://198.18.1.2:4433` (TCP + UDP) | `certs/connect-proxy.crt` |

Useful options:

- `--listen HOST:PORT` (repeatable) changes the listen addresses. The certificates are also valid for `localhost`,
  `127.0.0.1` and `::1`.
- On the proxy, `--allow ADDR[/MASK]:PORT[-PORT]` (repeatable) replaces the allowlist.
- On the server, `--alt-svc` advertises HTTP/3 via `Alt-Svc`.
- `--quic-initial-udp-payload N` sets the size of the QUIC packets sent, which quicly only raises to the size of the client's
  Initial packets (it does no path MTU discovery). The proxy defaults to 1452 bytes instead of quicly's 1280.
- To use other hostnames or IPs, regenerate the certificates, e.g.
  `EXTRA_SANS="DNS:speedtest.test,IP:10.0.0.2" server/scripts/gen-cert.sh speedtest-server`.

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

## Implementation notes

- `src/common.c` holds the plumbing that h2o's standalone server normally provides. It sets up TLS over TCP (OpenSSL, ALPN h2
  only) and QUIC (picotls with the fusion AES-GCM engine, ALPN h3). h2o serves HTTP/1.1 whenever ALPN does not select h2, so
  TCP handshakes that don't offer h2, or send no ALPN at all, are aborted with a `no_application_protocol` alert. It also
  provides a QUIC CID encryptor, a resumption-token generator (h2o's HTTP/3 server sends NEW_TOKEN frames and crashes without one), the
  listeners, CPU pinning and logging.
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
