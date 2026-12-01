# Firefox VPN Benchmarks

A benchmarking setup for Firefox's built-in VPN (aka IP protection), as a way to measure potential improvements / regressions when working on that corner of Firefox. You could consider it a fully local version of Max Inden's [Fireflare](https://github.com/mxinden/fireflare).

## Setup

- The benchmark drives Firefox to visit a local equivalent of Cloudflare's speed test under multiple configurations.
- Some configurations involve proxying, in which case traffic flows through a local equivalent of the Fastly proxy that Firefox normally uses.
- We use Linux networking tools to simulate link delays.

Repository structure:

- [`firefox-driver/`](firefox-driver): the Firefox driver.
- [`server/`](server): our local equivalents of `speed.cloudflare.com` and of Fastly's CONNECT / CONNECT-UDP proxy.
- [`netsim/`](netsim): utilities to simulate network conditions.
- [`sanity-checks/`](sanity-checks): a Go HTTP/3 client for checking the server's and the proxy's throughput outside Firefox.

See the readme in each directory for the full details.

## Quick start

_Note, the following commands assume that a locally built Firefox is available, see `firefox-driver`'s readme for details (and for all kinds of useful options). See also `netsim`'s readme for more simulated network scenarios._

```sh
make                         # builds the server and the proxy
netsim/netsim.py apply none  # set up the simulated network, `none` means no delays (requires sudo, changes are lost after reboot)
server/scripts/run-all.sh    # runs the server and the proxy (blocking)
cd firefox-driver && uv run main.py && uv run report.py   # runs the Firefox benchmark and reports the results, uses a locally built Firefox
```

## Fun facts

- Firefox's IP protection does not proxy loopback names and IPs, so our servers use the 198.18.0.0/15 range, which is reserved for benchmarking (see RFC 2544).
- When building Firefox locally, you should ensure the Rust crates are compiled with the necessary optimizations (which is _not_ the default). Feel free to use our [`mozconfig.release`](mozconfig.release), setting `MOZCONFIG=../proxy-bench/mozconfig.release` when you run `./mach build`.

## License

Licensed under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE))
- MIT License ([LICENSE-MIT](LICENSE-MIT))

at your option.
