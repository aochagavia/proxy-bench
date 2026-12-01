# Firefox driver (fireflare)

Drives Firefox to run the [`@cloudflare/speedtest`](https://github.com/cloudflare/speedtest) library against the self-hosted speed test server and proxy ([`../server`](../server)). It records throughput, latency, jitter, plus per-measurement points, and saves structured JSON results. A separate `report.py` renders the JSON files as a self-contained HTML report (summary table + boxplots). Runs of the same config (e.g. from `--repeat`) are aggregated. Runs of one config made with different Firefox builds, or that took different paths, are kept as separate rows.

## Report

The report puts five connection paths side by side: direct HTTP/2, direct HTTP/3, and Firefox's in-browser IP-protection (VPN) proxy reached three ways (HTTP/2 CONNECT, HTTP/3 CONNECT, and HTTP/3 MASQUE connect-udp), with throughput, latency, and jitter per path. Generate the data with `uv run main.py --matrix`, then render with `uv run report.py`, which writes `report.html` next to the latest run's results.

## Requirements

- Linux x86_64
- [uv](https://docs.astral.sh/uv/)
- Python 3.11+
- the server and proxy built and running (see below)
- an optimized Firefox build (see below), or a try build's URL for `--try-build`

geckodriver is downloaded on first run into `.cache/`. All commands below run from this directory (`firefox/`).

## Firefox build

By default fireflare runs the Firefox built in a mozilla-central checkout next to this repo, at
`../../firefox/obj-release/dist/bin/firefox`. Build it with [`mozconfig.release`](mozconfig.release), which configures it like
a CI `build-linux64/opt` job, in its own `obj-release/` objdir:

```
cd ../../firefox && MOZCONFIG=../proxy-bench/firefox/mozconfig.release ./mach build
```

The config matters: a default local build has Rust developer options on (no LTO, many codegen units), which has a massive
impact on HTTP/3 performance. `mozconfig.release` also sources the checkout's own `mozconfig`, if there is one (e.g. for
sccache). A plain mozilla-central checkout is enough to run all configs.

Alternatives: `--firefox PATH` runs any other binary, and `--try-build URL` downloads (into `.cache/`, once per URL) and runs
the build at URL. For a try push, that's the Linux x86_64 opt build job's `public/build/target.tar.xz` artifact:
`https://firefox-ci-tc.services.mozilla.com/api/queue/v1/task/<task-id>/runs/0/artifacts/public/build/target.tar.xz`.

## IP protection without signing in

`--vpn` runs need no Firefox Account. Normally IP protection only starts for a signed-in, entitled user, and fetches a proxy pass
from Mozilla's Guardian service first. Instead, before starting the proxy, `main.py` replaces the Firefox Account auth provider
(`IPProtectionService.authProvider`) with a local stub. The stub is always ready and hands out an unsigned pass that is valid
for a week. Firefox never checks the pass's signature, and the local proxy ignores the pass, so no request goes to Guardian.
`browser.ipProtection.enabled` is set at launch.

The persistent profile lives at `./profile/` (gitignored, created on first run) and is reused across runs. `--vpn` runs toggle
the proxy on; runs without `--vpn` turn it off.

## Run

1. In a separate terminal, build the server and proxy and start both (Ctrl-C stops them):

   ```
   make -C ../server && \
     SERVER_ARGS="--alt-svc" \
     PROXY_ARGS="--allow 198.18.2.2:8443 --allow 198.18.1.1:8080" \
     ../server/scripts/run-all.sh
   ```

   `--alt-svc` lets the h3 configurations discover HTTP/3. The proxy's `--allow` list keeps the default destination (the speed test server, `198.18.2.2:8443`), and adds the test page (`198.18.1.1:8080`), because the page is loaded through the proxy too. The addresses exist once the simulated network is up: `../netsim/netsim.py apply none`, or another scenario (see [`../netsim`](../netsim)). Each result records the scenario it ran in, `report.py` shows it, and `compare.py` warns when two sides differ.

2. Run fireflare:

   ```
   uv run main.py                # direct (HTTP/2)
   uv run main.py --h3           # direct HTTP/3
   uv run main.py --vpn          # through IP protection (CONNECT tunnel)
   uv run main.py --vpn --h3     # end-to-end HTTP/3 over MASQUE
   uv run main.py --matrix --try-build URL   # the matrix on a try build instead of the local one
   uv run main.py --matrix       # all five comparison paths, one result JSON each
   uv run main.py --matrix --repeat 5 --results-dir results/foo   # the matrix 5 times, for compare.py
   uv run main.py --matrix --profile   # also capture a Firefox Profiler "Networking" profile per run
   uv run main.py --debug        # tiny measurement set; for plumbing changes
   uv run main.py --headless     # no browser window (combinable with any of the above)
   ```

`--repeat N` runs the matrix N times back to back, so each config gets N results and the configs interleave (a slow drift in the machine hits all of them alike). Each invocation saves into a fresh `results/<utc-timestamp>/` directory; `--results-dir` picks the directory instead (e.g. to give a build's runs a memorable name). `results/` isn't checked in.

Use `--firefox PATH` or `--try-build URL` to run another build (see [Firefox build](#firefox-build)), and `--profile-dir DIR` to use a profile other than `./profile`.

Output JSON files land in `results/<utc-timestamp>/` (or `--results-dir`), named `<tag>-<utc-timestamp>.json`. The tag records, in order: the `--matrix` config label (only in matrix runs); `debug` (only with `--debug`); on `--vpn` runs `proxy-<v>` for the transport to the proxy (`h3` = QUIC with connect-udp negotiated to the proxy, `h2` = TCP CONNECT); and `origin-<v>` for the HTTP version negotiated with the origin, which reflects the destination tunnel method (`h2` = CONNECT, `h3` = connect-udp end to end).

How it works:

- The speed test server is `198.18.2.2:8443` (`--server`), the proxy `198.18.1.2:4433` (`--proxy`), and the test page is served at `http://198.18.1.1:8080/` (`--page-host`, `--page-port`). IP protection never proxies loopback or private names and IPs. So everything uses 198.18.0.0/15, the range reserved for benchmarking (RFC 2544). [netsim](../netsim) puts the server and the proxy in their own network namespaces, joined to Firefox by links with the scenario's delays. Firefox and the page stay in the root namespace.
- The proxy is configured through `browser.ipProtection.override.serverlist`, as MASQUE with a CONNECT fallback, or just CONNECT when HTTP/3 is disabled.
- Alt-Svc is turned off for the non-h3 configurations, so they stay on TCP even though the server advertises HTTP/3. The h3 configurations prime Alt-Svc with one request, then drop all connections, so the speed test opens fresh HTTP/3 ones.
- The self-signed certificates are accepted through WebDriver's insecure-certs mode. `network.http.http3.disable_when_third_party_roots_found` is turned off, otherwise Firefox refuses HTTP/3 to them.
- The origin's HTTP version comes from Resource Timing's `nextHopProtocol`.

## Comparing two sets of runs (`compare.py`)

```
uv run compare.py results/20261127T124409Z results/try
```

For each config in both directories, `compare.py` prints each side's median and range (across runs) for download, upload and latency, the change from A to B, and a verdict. Each result JSON counts as one data point. A run can sit 5-10% from its build's mean, so record at least 3 runs per side (`--repeat 5` is better). With fewer, `compare.py` shows the numbers but gives no verdict. A change is marked real only when the two sides' ranges don't overlap. With 5 runs per side that is roughly a Mann-Whitney test at p < 0.01.

It also checks that both sides took the same connection path for each config. It uses the two TCP-only configs (1 and 3) as a control: they barely touch the HTTP/3 code, so if they move by more than 5%, the machine changed between the sides and the other differences are suspect. Each result records the Firefox build it ran on (version, BuildID and, for try builds, the changeset), and `compare.py` prints it for each side. Older results only have the version from the user agent.

## Loaded-latency probe (`probe.py`)

`probe.py` looks at latency under load in more detail than the speed test does. It runs one large transfer at a time against the self-hosted server (start it as above), with a zero-byte ping every ~20 ms alongside, and records each ping's send time and time to first byte. That shows *how* latency behaves during a transfer: every ping a little slower (a standing queue), or one ping that waits for the whole transfer (head-of-line blocking). A run takes ~20 s.

```
uv run probe.py 5 --profile-dir profile-local
uv run probe.py 5 --mode upload --bytes 50000000      # uploads instead of downloads
uv run probe.py 2 --ping-priority high                # pings with fetch(..., {priority: 'high'})
uv run probe.py 5 --env MOZ_LOG=timestamp,nsHttp:5 --env MOZ_LOG_FILE=/tmp/fx.log
uv run probe.py 5 --pref network.http.http3.enable_qlog=true --env TMPDIR=/tmp/qlog
```

The argument is a `--matrix` configuration, by number or label (`5` or `5-proxy-h3masque`). It takes the same `--firefox`, `--try-build URL`, `--profile-dir`, `--headless`, `--server`, `--proxy` and `--page-port` options as `main.py`, plus `--pref` and `--env` for Firefox prefs and environment variables (e.g. logging, or switches in a local build). It prints a per-round summary (throughput, ping percentiles, the first pings and the slow ones, each as `sent at +ms: ttfb ms`), and saves the full result to `results/probe-<utc-timestamp>/` (or `--results-dir`). With `enable_qlog`, Firefox writes qlog files for each QUIC connection under `$TMPDIR/qlog_<pid>/`. `--pref` values apply to that run only: they're removed from the profile afterwards, so a one-off `enable_qlog` doesn't stay on (qlog writes every packet, GBs per run, and costs throughput).

## Files

- `main.py`: finds (or downloads) Firefox, downloads geckodriver, drives Firefox through WebDriver (IP protection, prefs, profiler), runs one configuration or the `--matrix`, and saves results.
- `probe.py`: the loaded-latency probe, built on `main.py`.
- `facts.py`: names a run's connection path (transport to the proxy, tunnel, origin HTTP version). Shared by `main.py` and `report.py`.
- `report.py`: renders a results directory (by default the latest `results/<utc-timestamp>/`) as `report.html` inside it.
- `compare.py`: compares two result directories, config by config.
- `mozconfig.release`: the mozconfig for the default local Firefox build.
- `pages/`: the pages Firefox loads. `speedtest.html` runs the speed test, `probe.html` the probe. Both are served by the driver itself on `198.18.1.1:8080`.
- `results/`: run results, one directory per run. Not checked in.
