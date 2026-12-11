# Firefox driver

Drives Firefox to visit our local equivalent of Cloudflare's speed test under multiple configurations. For each configuration, it measures throughput, latency, and jitter, storing that configuration's results in a JSON file.

## Quick start

Assuming that the server and proxy are running, you can run:

```bash
uv run main.py     # runs all configurations
uv run report.py   # generates a `report.html` next to the latest run's results
uv run compare.py results/foo results/bar   # compares measurements between two named runs
```

## Running the benchmarks (`main.py`)

By example:

```bash
uv run main.py                     # runs all configurations (results will be at `results/<timestamp>/<configuration>.json`)
uv run main.py proxy-h3masque      # run just one configuration
uv run main.py direct-h3 proxy-h3masque   # run a subset of the configurations, in the given order
uv run main.py --try-build URL     # use a try build of Firefox instead of the local one
uv run main.py --firefox PATH      # use the specified Firefox binary (defaults to `../../firefox/obj-release/dist/bin/firefox`)
uv run main.py --repeat 5 --results-dir results/foo   # repeat the run 5 times and store the results in a named (non-timestamped) dir
uv run main.py --profile           # also capture a Firefox Profiler "Networking" profile per run
uv run main.py --debug             # smaller transfers, for quickly sanity-checking small changes
uv run main.py --headed            # show the browser, which otherwise runs headless
```

When running a Firefox binary from a try push, you'll most likely want the Linux x86_64 opt build job's `public/build/target.tar.xz` artifact (the URL will be something like `https://firefox-ci-tc.services.mozilla.com/api/queue/v1/task/<task-id>/runs/0/artifacts/public/build/target.tar.xz`).

The available configurations to run are:

| name | path |
|---|---|
| `direct-h2` | direct over HTTP/2 |
| `direct-h3` | direct over HTTP/3 |
| `proxy-h2connect` | HTTP/2 to the proxy, CONNECT tunnel, HTTP/2 to the origin |
| `proxy-h3connect` | HTTP/3 to the proxy, CONNECT tunnel, HTTP/2 to the origin |
| `proxy-h3masque` | HTTP/3 to the proxy, MASQUE (connect-udp) tunnel, HTTP/3 to the origin |

### Result numbers

The logic around result numbers is centralized in [`metrics.py`](metrics.py). Throughput and
latency numbers are stored in the `raw` field of the JSON file. Information about packet loss is
under `loss` (see [`loss.py`](loss.py) for the format).

We normally use `report.py` to summarize the results as a web document with tables and graphs, but
you can obviously use your own python scripts to directly analyze the JSON files themselves.

## Comparing two sets of runs (`compare.py`)

It is recommended to use `--repeat 3` to gather enough samples when comparing results.

## Latency under load probe (`latency_under_load.py`)

A debugging utility for investigating latency under load in more detail, meant for AI agents.

Example usage:

```bash
uv run latency_under_load.py proxy-h3masque
uv run latency_under_load.py proxy-h3masque --mode upload --bytes 50000000   # uploads instead of downloads
uv run latency_under_load.py direct-h3 --ping-priority high                  # pings with fetch(..., {priority: 'high'})
uv run latency_under_load.py proxy-h3masque --env MOZ_LOG=timestamp,nsHttp:5 --env MOZ_LOG_FILE=/tmp/fx.log
uv run latency_under_load.py proxy-h3masque --pref network.http.http3.enable_qlog=true --env TMPDIR=/tmp/qlog
```

It takes roughly the same options as `main.py`, with additional `--pref` and `--env` options for Firefox prefs and environment variables. It prints a per-round summary, and saves the full result to `results/latency-under-load-<utc-timestamp>/`.
