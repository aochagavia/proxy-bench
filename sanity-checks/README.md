# Sanity checks

Tools for double-checking the server's and the proxy's throughput outside Firefox. When a Firefox configuration looks slow,
they help to tell whether the bottleneck is in Firefox or in our server / proxy.

With the server and proxy running (`server/scripts/run-all.sh`), from the repo root:

```sh
make -C sanity-checks          # builds sanity-checks/build/h3client
sanity-checks/bench-h3.sh      # HTTP/3 download and upload throughput, direct and through the proxy (CONNECT-UDP)
sanity-checks/bench-h3.sh -d up -p 4 -r 5   # uploads only, 4 concurrent clients, 5 runs per mode
```

`bench-h3.sh` prints throughput together with the proxy's and server's CPU usage (100% is one core, and each program is
pinned to one) and the kernel's UDP receive-buffer drops, summed over the Firefox, proxy and server network namespaces.
The throughput figure uses wall time, which includes connection and tunnel setup, so it reads a bit lower than steady
state.

The client can also be used on its own (run it from the repo root so it finds `server/certs/`):

```sh
sanity-checks/build/h3client -post 50000000                                   # one 50 MB upload, direct
sanity-checks/build/h3client -proxy https://198.18.1.2:4433 -get 100000000    # one 100 MB download through the proxy
sanity-checks/build/h3client -proxy https://198.18.1.2:4433 -quick            # an abridged speed test sequence
```

## Caveats

- A single Go client is CPU-bound well below what the proxy can carry, especially for proxied downloads (about
  150 Mbit/s, much less than Firefox). Treat its numbers as a lower bound for the proxy, and use `-p` to push harder.
- Through the proxy, the client uses 1200-byte packets without PMTUD for the inner connection, so that they fit into a
  datagram on the outer connection.
