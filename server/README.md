# Speed test server and proxy

A high-performance speed test server and forward proxy for benchmarking Firefox's built-in VPN.

Main features common to both servers:

- HTTPS-only, with self-signed certificates.
- HTTP/2 and HTTP/3 support.
- HTTP/1.1 endpoint to retrieve connection stats (`GET /__stats[?since=ID]`), exposed through a unix socket (`/tmp/proxy-bench-speedtest-server-stats.sock` or
`/tmp/proxy-bench-connect-proxy-stats.sock`). The stats are quicly's
counters for HTTP/3 connections, and the kernel's `tcp_info` for TCP connections.
- Buffer bloat prevention:
  - At most 128 KiB of unsent TCP data (`TCP_NOTSENT_LOWAT`) in the send buffers.
  - Fixed buffers for UDP sockets (`SO_RCVBUF` and `SO_SNDBUF` are set to 2 MiB).

The speed test server exposes an API compatible with the [`@cloudflare/speedtest`](https://www.npmjs.com/package/@cloudflare/speedtest) client:

- `GET /__down?bytes=N` returns N bytes of `0`s.
- `POST /__up?bytes=N` streams the request body and discards it.
- `POST /__results` accepts the final results the client posts.

Main features of the proxy server:

- HTTP CONNECT (TCP) over HTTP/2 and HTTP/3.
- CONNECT-UDP (RFC 9298, `/.well-known/masque/udp/{host}/{port}/`) over HTTP/3, with UDP payloads carried as HTTP Datagrams
  (RFC 9297). The capsule fallback is deliberately not supported.
- Higher initial MTU in the outer connection, to ensure the inner connection's datagrams fit.
- Buffer bloat prevention:
  - Fixed receive buffers on TCP connections (`SO_RCVBUF` is set to 2 MiB).
  - A 4 MiB HTTP/2 and HTTP/3 flow-control window per tunnel (down from h2o's default of 16 MiB).
- Destinations are restricted by an allowlist that is checked against resolved IP addresses. It allows the speed test
  server (`198.18.2.2:8443`) and the page the Firefox driver serves (`198.18.1.1:8080`), which Firefox loads through the
  proxy too.

## Build

```sh
make -C server   # clones h2o at a pinned commit, applies patches/, builds both programs into build/,
                 # generates certs/ and downloads the npm speedtest client into www/
```

## Run

```sh
../netsim/netsim.py apply none   # once after each reboot, see ../netsim
scripts/run-all.sh
```

The programs listen on addresses that [netsim](../netsim) sets up, each in its own network namespace (`pb-server`, `pb-proxy`).

`run-all.sh` starts both programs. It picks the two least-busy CPUs on different physical cores, pins one program to each, and logs to stdout and to `server/logs/{speedtest-server,connect-proxy}.log`.

## Logs

The proxy logs the moment each tunnel is established, then a request line and a `tunnel-closed` line when it ends:

```
… [connect-proxy] tunnel-established conn=5 client=198.18.1.1:46828 HTTP/2 CONNECT target=198.18.2.2:8443 setup_ms=0.704 proxy_status="h2o; next-hop="198.18.2.2""
… [connect-proxy] tunnel-established conn=1 client=198.18.1.1:58454 HTTP/3 CONNECT-UDP target=/.well-known/masque/udp/198.18.2.2/8443/ udp_payload=datagrams setup_ms=1.593 …
… [connect-proxy] request HTTP/3 198.18.1.1 "CONNECT 198.18.1.2:4433 /.well-known/masque/udp/198.18.2.2/8443/" status=200 req_body=0 resp_body=0 …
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
… [speedtest-server] request HTTP/3 198.18.1.1 "GET /__down?bytes=100000000&measId=4180914843164543" status=200 req_body=0 resp_body=100000000 duration=0.385
```

## Implementation notes

We have a bunch of patches on top of h2o:

- `patches/h2o-01-connect-eyeballs-timer.patch` fixes an h2o assertion failure.
- `patches/h2o-02-connect-udp-throughput.patch` reduces packet drops in CONNECT-UDP with HTTP Datagrams.
- `patches/h2o-03-connect-udp-datagrams-only.patch` removes the capsule fallback:
  - It adds `h2o_http3_server_peer_supports_datagrams()`, which the proxy uses to refuse non-datagram CONNECT-UDP before the
    tunnel is established.
  - In h2o's CONNECT-UDP handler, it refuses capsules sent by the client (resetting the stream) and closes the tunnel instead of
    falling back to capsules. That covers requests that arrive before the client's SETTINGS.
- `patches/h2o-04-connect-udp-keep-unsent-datagrams.patch` stops CONNECT-UDP datagrams from being dropped when quicly can't send them all at once:
  - quicly now keeps DATAGRAM frame payloads that didn't fit into the packets of a `quicly_send` call and sends them on the next
    call, instead of discarding them. It also gains `quicly_num_pending_datagram_frames()`.
  - h2o's HTTP/3 send loop sends up to 8 batches per call while DATAGRAM frames remain queued, so they don't pile up in quicly's
    fixed-size queue (beyond which they are dropped).
- `patches/h2o-05-connect-udp-gso-egress.patch` enables GSO in the proxy.
