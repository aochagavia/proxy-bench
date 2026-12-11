"""Headline numbers for one speed test run, computed from its `raw` samples.

Used by report.py, compare.py and main.py, so they all report the same
numbers. Each function takes one result JSON (as a dict) and returns one
number for that run; aggregating across runs is up to the caller.

Why not use the library's own aggregates (`getSummary()` and the `*Points`
getters)? Some reasons:
- Its download/upload figure is the 90th percentile of every transfer's speed,
  pooled across all transfer sizes, so it mixes transfers dominated by round-trip
  time and slow start with long ones that reach sustained throughput.
- Its latency is `ttfb - serverTime` floored at 0, which underflows.
- Its loaded-latency points (`getDownLoadedLatencyPoints()`/`getUpLoadedLatencyPoints()`) skip every
  transfer size where any transfer took less than `loadedRequestMinDuration`
  (250 ms), so on fast paths the upload list is empty and the summary's
  `upLoadedLatency` is 0, even though `raw` holds pings for every upload.

The headline numbers here:

- Throughput: the median speed of the transfers at the largest size in the
  run's plan (250 MB down, 50 MB up), the ones that give the congestion
  controller the most time to get up to speed.
- Idle latency: the median ttfb of the standalone pings.
- Latency under load: the median ttfb of the pings sent while those same
  largest transfers were running, so throughput and loaded latency describe the
  same transfers.
- Jitter: the mean absolute difference between consecutive idle pings' ttfb
  (the library's definition, applied to ttfb instead of its `ping`).
"""

from __future__ import annotations

import statistics

# The speed test's measurement types, by the direction they're stored under in
# `raw`.
DIRECTIONS = ("download", "upload")


def _buckets(r: dict, kind: str) -> dict[int, dict]:
    """The run's per-size buckets for `kind` ("download" or "upload"), keyed by
    transfer size in bytes. Each bucket has `timings` (one per transfer) and
    `sideLatency` (the pings sent while those transfers ran)."""
    results = ((r.get("raw") or {}).get(kind) or {}).get("results") or {}
    return {int(float(size)): b for size, b in results.items()}


def planned_counts(r: dict) -> dict[tuple[str, int], int]:
    """How many samples the run's plan asked for, keyed by (kind, bytes); idle
    pings are ("latency", 0)."""
    out: dict[tuple[str, int], int] = {}
    for m in r["plan"]:
        if m["type"] == "latency":
            key, n = ("latency", 0), m["numPackets"]
        elif m["type"] in DIRECTIONS:
            key, n = (m["type"], int(m["bytes"])), m["count"]
        else:
            continue
        out[key] = out.get(key, 0) + n
    return out


def headline_size(r: dict, kind: str) -> int | None:
    """The transfer size the headline throughput is taken from: the largest
    size the plan has for `kind`."""
    sizes = [size for k, size in planned_counts(r) if k == kind]
    return max(sizes) if sizes else None


def bandwidth_points(r: dict, kind: str) -> list[tuple[int, float]]:
    """(transfer size in bytes, bits per second) for every transfer the run
    recorded. The library already dropped the ones it couldn't compute a speed
    for (see `sample_shortfalls`)."""
    return [(size, t["bps"])
            for size, b in sorted(_buckets(r, kind).items())
            for t in b.get("timings") or [] if t.get("bps")]


def throughput(r: dict, kind: str) -> float | None:
    """Median bits per second of the transfers at the headline size."""
    size = headline_size(r, kind)
    vals = [bps for s, bps in bandwidth_points(r, kind) if s == size]
    return statistics.median(vals) if vals else None


# Latency is ttfb (`responseStart - requestStart`), straight from the
# browser's resource timing, rather than the library's `ping`. The library
# computes `ping` as `ttfb - serverTime`, where serverTime is the server's
# self-reported handling time, and floors it at 0. Whenever serverTime lands
# above ttfb the sample underflows to exactly 0, reporting failure as speed.
# ttfb can't underflow. It is RTT plus the server's pre-header work, which
# every config pays equally, so it stays comparable across our configs.
def latency_points(r: dict, kind: str) -> list[float]:
    """Per-ping ttfb in ms. `kind` is "idle" for the standalone pings, or
    "download"/"upload" for the pings sent during that direction's transfers
    at the headline size."""
    if kind == "idle":
        timings = ((((r.get("raw") or {}).get("latency") or {})
                    .get("results") or {}).get("timings") or [])
    else:
        bucket = _buckets(r, kind).get(headline_size(r, kind)) or {}
        timings = bucket.get("sideLatency") or []
    return [t["ttfb"] for t in timings if t.get("ttfb") is not None]


def latency(r: dict, kind: str) -> float | None:
    """Median ttfb in ms of `latency_points(r, kind)`."""
    pts = latency_points(r, kind)
    return statistics.median(pts) if pts else None


def jitter(r: dict) -> float | None:
    """Mean absolute difference in ms between consecutive idle pings' ttfb."""
    pts = latency_points(r, "idle")
    if len(pts) < 2:
        return None
    return sum(abs(a - b) for a, b in zip(pts, pts[1:])) / (len(pts) - 1)


def sample_shortfalls(r: dict) -> list[str]:
    """Sizes that got fewer samples than the plan asked for, e.g. "download
    100 kB: 4 of 16". The library silently drops a transfer when the browser
    has no resource timing for it or it can't compute a speed for it (e.g. a
    duration of 0 ms)."""
    out = []
    for (kind, size), want in sorted(planned_counts(r).items()):
        if kind == "latency":
            got = len(latency_points(r, "idle"))
            what = "idle pings"
        else:
            got = len((_buckets(r, kind).get(size) or {}).get("timings") or [])
            what = f"{kind} {fmt_bytes(size)}"
        if got != want:
            out.append(f"{what}: {got} of {want}")
    return out


def fmt_bytes(n: float) -> str:
    for unit, scale in [("GB", 1e9), ("MB", 1e6), ("kB", 1e3)]:
        if n >= scale:
            return f"{n / scale:g} {unit}"
    return f"{int(n)} B"
