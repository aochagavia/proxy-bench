"""Render an HTML report from the JSON runs in a results directory.

Usage: `uv run report.py [DIR]` → writes `DIR/report.html` (DIR defaults to
the latest `results/<utc-timestamp>/`, i.e. the last `main.py` run).

Runs are aggregated per connection path: a directory from
`main.py --repeat N` has N runs of each config, and the report shows
one row, card, and chart color per config rather than per run. Headline
numbers are the median across runs, with the range next to them. Each run's
number counts once, so one bad run can't drag a config's figure the way it
would drag a mean. Runs of one config that used different Firefox builds or
took different paths are not merged: each combination gets its own row.

Layout: one explained section per path (what its runs actually did, across the
three connection dimensions), then a compact metrics table, then the graphs.
"""

from __future__ import annotations

import argparse
import html
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import plotly.graph_objects as go
from plotly.offline import get_plotlyjs

import loss
from facts import config_order, pretty_http, run_facts, short_name

ROOT = Path(__file__).parent
RESULTS = ROOT / "results"


def pretty_ts(ts: str) -> str:
    """'20260608T182634Z' → '2026-06-08 18:26:34 UTC'."""
    try:
        return datetime.strptime(ts, "%Y%m%dT%H%M%SZ").strftime(
            "%Y-%m-%d %H:%M:%S UTC")
    except ValueError:
        return ts or "-"


def latest_results() -> Path | None:
    """The newest results/<utc-timestamp>/ directory, if any."""
    dirs = []
    for d in RESULTS.glob("*/"):
        try:
            dirs.append((datetime.strptime(d.name, "%Y%m%dT%H%M%SZ"), d))
        except ValueError:
            continue  # latency-under-load-* runs, or a hand-named --results-dir
    return max(dirs)[1] if dirs else None


def load_runs(results: Path) -> list[dict]:
    runs = []
    for p in sorted(results.glob("*.json")):
        if p.name.endswith(".profile.json"):
            continue  # Gecko profiler capture, not a speed-test result
        r = {"file": p.name, "ts": p.stem.rpartition("-")[2],
             **json.loads(p.read_text())}
        prof = p.with_name(p.stem + ".profile.json")
        r["profile_file"] = prof.name if prof.exists() else None
        r["facts"] = run_facts(r)
        r["name"] = short_name(r["facts"])
        runs.append(r)
    return runs


def build_name(r: dict) -> str:
    """The Firefox build a run used. Results saved before main.py recorded
    `build` only have the version in the user agent."""
    b = r.get("build")
    if b:
        name = f"Firefox {b.get('version', '?')} (build {b.get('buildId', '?')}"
        if b.get("sourceStamp"):
            name += f", rev {b['sourceStamp'][:12]}"
        return name + ")"
    ua = r.get("userAgent") or ""
    if "Firefox/" in ua:
        return f"Firefox {ua.rpartition('Firefox/')[2]} (from user agent)"
    return "unknown build"


def scenario_name(r: dict) -> str:
    """The network scenario (../netsim) a run used, e.g. `none` or
    `realistic (firefox-proxy 10 ms, ...)`. Results saved before netsim existed
    ran over plain loopback."""
    if "netsim" not in r:
        return "loopback (before netsim)"
    state = r["netsim"]
    if state is None or not state.get("links"):
        return "unknown network"
    delays = ", ".join(f"{link} {v['delay_ms']:g} ms"
                       for link, v in state["links"].items())
    return f"{state['name']} ({delays})"


def group_runs(runs: list[dict]) -> list[dict]:
    """Group runs by config.

    Runs of one config are merged only if they took the same path, used the
    same build and ran in the same network scenario. Otherwise each
    combination is its own group, named after what sets it apart, and a
    warning says so: merging, say, a 157 and a 163 run would make a median of
    two different things."""
    groups: dict[tuple[str, str, str, str], list[dict]] = defaultdict(list)
    for r in runs:
        groups[(r["config"], r["name"], build_name(r),
                scenario_name(r))].append(r)
    by_config: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    for key in groups:
        by_config[key[0]].append(key)
    for config, keys in sorted(by_config.items(), key=lambda kv: config_order(kv[0])):
        if len(keys) > 1:
            print(f"warning: runs of {config} differ in path, build or network "
                  f"scenario, so they are shown as {len(keys)} separate rows: "
                  + "; ".join(f"{name}, {build}, {scenario}"
                              for _, name, build, scenario in sorted(keys)),
                  file=sys.stderr)
    out = []
    for key in sorted(groups, key=lambda k: (config_order(k[0]), k[1:])):
        config, name, build, scenario = key
        siblings = by_config[config]
        label = name
        if len({k[2] for k in siblings}) > 1:
            label += f" · {build}"
        if len({k[3] for k in siblings}) > 1:
            label += f" · {scenario.split(' (')[0]}"
        out.append({"config": config, "name": label, "build": build,
                    "scenario": scenario, "facts": groups[key][0]["facts"],
                    "runs": groups[key]})
    return out


def fmt_bytes(n: float) -> str:
    for unit, scale in [("GB", 1e9), ("MB", 1e6), ("kB", 1e3)]:
        if n >= scale:
            return f"{n / scale:g} {unit}"
    return f"{int(n)} B"


def run_sections(groups: list[dict]) -> str:
    """One explained card per path: the name, a plain-English description of
    the path, the key facts (the three dimensions), and the runs behind it."""
    out = []
    for g in groups:
        f = g["facts"]
        if not f["proxied"]:
            expl = (f"Firefox connects straight to the origin with no proxy; "
                    f"the origin serves over {f['origin']}.")
            rows = [("Connection to proxy", "Direct (none)"),
                    ("Proxy tunnel", "n/a"),
                    ("HTTP to origin", f["origin"])]
        elif "udp" in f["tunnel"]:
            expl = (f"Firefox reaches the IP-protection proxy over "
                    f"<b>{f['transport']}</b>, then uses MASQUE "
                    f"<code>connect-udp</code> to tunnel QUIC all the way to the "
                    f"origin, so the origin connection is <b>{f['origin']}</b> "
                    f"end to end.")
            rows = [("Connection to proxy", f["transport"]),
                    ("Proxy tunnel", f["tunnel"]),
                    ("HTTP to origin", f["origin"]),
                    ("Proxy host", f"{f['host']}:{f['port']}")]
        else:
            expl = (f"Firefox reaches the IP-protection proxy over "
                    f"<b>{f['transport']}</b>, then opens a classic "
                    f"<code>CONNECT</code> (TCP) tunnel to the origin, so the "
                    f"origin connection is <b>{f['origin']}</b>.")
            rows = [("Connection to proxy", f["transport"]),
                    ("Proxy tunnel", f["tunnel"]),
                    ("HTTP to origin", f["origin"]),
                    ("Proxy host", f"{f['host']}:{f['port']}")]
        rows.append(("Firefox build", g["build"]))
        rows.append(("Network scenario", g["scenario"]))
        for i, r in enumerate(g["runs"], start=1):
            run = f"{pretty_ts(r.get('ts', ''))} · {r['file']}"
            if r.get("profile_file"):
                run += f" · profile (Networking preset): {r['profile_file']}"
            rows.append((f"Run {i}" if len(g["runs"]) > 1 else "Run", run))
        dl = "".join(
            f"<dt>{html.escape(k)}</dt><dd>{html.escape(str(v))}</dd>"
            for k, v in rows
        )
        n = len(g["runs"])
        out.append(
            f"<details class='run'><summary>{html.escape(g['name'])}"
            f"{f' ({n} runs)' if n > 1 else ''}</summary>"
            f"<p>{expl}</p><dl>{dl}</dl></details>"
        )
    return "".join(out)


# @cloudflare/speedtest reports each latency sample as `ping`, which is
# `ttfb - serverTime` floored at 0, where serverTime is the server's
# self-reported handling time. Whenever serverTime lands above ttfb the sample
# underflows to exactly 0, reporting failure as speed.
#
# Use ttfb instead: `responseStart - requestStart`, straight from the browser's
# ResourceTiming, nothing subtracted. It cannot underflow. It is RTT plus the
# server's pre-header work, which every config pays equally, so it stays
# comparable across our configs.

# A transfer only counts as "load" if it lasted a while, so the library ignores
# size buckets whose requests all finished faster than this when computing
# latency under load. It is a floor on the transfer, not on the ping: at 300
# Mbps a 100 kB request is done in ~3 ms and loads nothing, so only the 10 MB
# and larger buckets qualify. Mirrors the library's `loadedRequestMinDuration`.
LOADED_MIN_TRANSFER_MS = 250
LOADED_LATENCY_MAX_POINTS = 50  # library's loadedLatencyMaxPoints, as we set it


def ttfb_points(r: dict, kind: str) -> list[float]:
    """Per-sample ttfb in ms for one of the three latency measurements.

    `idle` reads the standalone latency measurement. `download`/`upload` read
    the pings the library fires alongside each transfer, which it stores per
    size bucket as `sideLatency`; mirror its own bucket selection so these line
    up with the measurements it would have reported.
    """
    raw = r.get("raw") or {}
    if kind == "idle":
        timings = ((raw.get("latency") or {}).get("results") or {}).get("timings") or []
        return [t["ttfb"] for t in timings if t.get("ttfb") is not None]
    pts: list[float] = []
    for bucket in ((raw.get(kind) or {}).get("results") or {}).values():
        timings = bucket.get("timings") or []
        if not timings:
            continue
        if min(t.get("duration") or 0 for t in timings) < LOADED_MIN_TRANSFER_MS:
            continue
        pts += [t["ttfb"] for t in (bucket.get("sideLatency") or []) if t.get("ttfb") is not None]
    return pts[-LOADED_LATENCY_MAX_POINTS:]


def run_metric(r: dict, key: str) -> float | None:
    """One run's headline number for a metric: the speed test's own summary
    value, or for latency the median ttfb of that run's pings."""
    if key.startswith("ttfb:"):
        pts = ttfb_points(r, key[len("ttfb:"):])
        return statistics.median(pts) if pts else None
    return (r.get("summary") or {}).get(key)


def fmt_agg(vals: list[float], scale: float, decimals: int) -> str:
    """Median across runs as table-cell HTML, with the range across runs below
    it when the runs disagree."""
    if not vals:
        return "-"
    vs = [v / scale for v in vals]
    med = f"{statistics.median(vs):.{decimals}f}"
    lo, hi = f"{min(vs):.{decimals}f}", f"{max(vs):.{decimals}f}"
    if lo == hi:
        return med
    return f"{med}<br><span class='range'>{lo}–{hi}</span>"


def metrics_table(groups: list[dict]) -> str:
    """Compact metrics-only table, one row per path; qualitative details live in
    the path sections."""
    def agg(key: str, scale: float = 1.0, decimals: int = 1):
        def cell(g: dict) -> str:
            vals = [v for v in (run_metric(r, key) for r in g["runs"])
                    if v is not None]
            return fmt_agg(vals, scale, decimals)
        return cell
    cols = [
        ("Path", lambda g: html.escape(g["name"])),
        ("Runs", lambda g: str(len(g["runs"]))),
        ("Download (Mbps)", agg("download", 1e6, 0)),
        ("Upload (Mbps)",   agg("upload", 1e6, 0)),
        ("Latency idle (ms)",  agg("ttfb:idle")),
        ("Latency ↓load (ms)", agg("ttfb:download")),
        ("Latency ↑load (ms)", agg("ttfb:upload")),
        ("Jitter (ms)",         agg("jitter")),
    ]
    thead = "".join(f"<th>{html.escape(n)}</th>" for n, _ in cols)
    rows = "".join(
        "<tr>" + "".join(f"<td>{fn(g)}</td>" for _, fn in cols) + "</tr>"
        for g in groups
    )
    table = f"<table><thead><tr>{thead}</tr></thead><tbody>{rows}</tbody></table>"
    if any(len(g["runs"]) > 1 for g in groups):
        table += ("<p class='note'>Each figure is the median across a path's "
                  "runs of that run's own number, with the range across runs "
                  "below it (left out when all runs agree). Use <code>compare.py</code> to tell whether two "
                  "sets of runs really differ.</p>")
    return table


def loss_table(groups: list[dict]) -> str:
    """Packet loss per path (see loss.py): the share of packets the senders
    declared lost in each direction, and the kernel's drop and retransmission
    counters, which say where drops happened."""
    runs_with_loss = [r for g in groups for r in g["runs"] if r.get("loss")]
    if not runs_with_loss:
        return ""

    def pct(direction: str, key: str):
        """The median share across runs, followed by each hop's when the path
        has a sender per hop (TCP over CONNECT)."""
        def cell(g: dict) -> str:
            vals, per_hop = [], {}
            for r in g["runs"]:
                dl = loss.direction_loss(r.get("loss") or {}, direction)
                if dl:
                    vals.append(100 * dl[key])
                    for seg in dl["segments"]:
                        per_hop.setdefault("+".join(seg["hops"]), []).append(
                            100 * seg[key] / seg["sent"])
            out = fmt_agg(vals, 1.0, 3)
            if len(per_hop) > 1:
                out += "<br><span class='range'>" + " · ".join(
                    f"{html.escape(h)}: {statistics.median(v):.3f}"
                    for h, v in sorted(per_hop.items())) + "</span>"
            return out
        return cell

    def kernel(g: dict) -> str:
        per_run = [loss.kernel_events(r["loss"]) for r in g["runs"] if r.get("loss")]
        names = sorted({k for events in per_run for k in events})
        if not names:
            return "none"
        return "<br>".join(
            f"{html.escape(k)}: " + " / ".join(str(e.get(k, 0)) for e in per_run)
            for k in names)

    def errors(g: dict) -> str:
        errs = [e for r in g["runs"] for e in (r.get("loss") or {}).get("errors", [])]
        return "<br>".join(html.escape(e) for e in errs) or "-"

    cols = [
        ("Path", lambda g: html.escape(g["name"])),
        ("Upload lost (%)", pct("upload", "lost")),
        ("Upload spurious (%)", pct("upload", "spurious")),
        ("Download lost (%)", pct("download", "lost")),
        ("Download spurious (%)", pct("download", "spurious")),
        ("Kernel drops / TCP retransmissions", kernel),
    ]
    if any((r.get("loss") or {}).get("errors") for r in runs_with_loss):
        cols.append(("Measurement errors", errors))
    thead = "".join(f"<th>{html.escape(n)}</th>" for n, _ in cols)
    rows = "".join(
        "<tr>" + "".join(f"<td>{fn(g)}</td>" for _, fn in cols) + "</tr>"
        for g in groups)
    return (
        "<h2>Packet loss</h2>"
        f"<table><thead><tr>{thead}</tr></thead><tbody>{rows}</tbody></table>"
        "<p class='note'><b>Upload / download lost</b>: the packets the senders "
        "declared lost, as a share of the packets they sent (median across "
        "runs): Firefox's (neqo, or TCP via <code>ss</code>) and the proxy's "
        "TCP connections to the server for uploads, the server's and proxy's "
        "(quicly, or TCP via <code>tcp_info</code>) for downloads. Over MASQUE, "
        "the inner connection runs end to end, so it counts loss on both hops "
        "and inside the proxy. Over CONNECT, TCP ends at the proxy, so each hop "
        "has its own sender: the path's share combines the hops', shown below "
        "it. Firefox's TCP figures only cover the connections still open at "
        "the end of the run. "
        "<b>Spurious</b>: packets declared lost but acknowledged later, or "
        "TCP retransmissions the peer reported as duplicates (DSACK); they "
        "are left out of the lost share, and point at loss detection firing "
        "too early (e.g. on reordering) rather than at drops. "
        "<b>Kernel drops / TCP retransmissions</b>: counter increases during the "
        "run in each network namespace (one value per run). Firefox's are its "
        "namespace's, which is the host's, so other traffic on the host can "
        "add to them. The UDP and link counters count skbs, which with GSO and "
        "GRO are batches of up to tens of packets, so they tell where packets "
        "were dropped rather than how many. <code>RetransSegs</code> is not "
        "loss as such: it includes tail loss probes and spurious "
        "retransmissions, of which <code>TCPDSACKRecv</code> counts the ones "
        "the peer reported. Details per connection are in each run's JSON, under "
        "<code>loss</code>.</p>")


def fig_runs(groups: list[dict]) -> go.Figure:
    """Each run's download and upload as one dot, per path. Shows how much the
    headline numbers move from run to run, which the pooled charts above hide."""
    metrics = [("download", "download"), ("upload", "upload")]
    fig = go.Figure()
    for g in groups:
        xs, ys, text = [], [], []
        for label, key in metrics:
            for r in g["runs"]:
                v = run_metric(r, key)
                if v is not None:
                    xs.append(label)
                    ys.append(v / 1e6)
                    text.append(pretty_ts(r.get("ts", "")))
        fig.add_box(name=g["name"], x=xs, y=ys, text=text, boxpoints="all",
                    jitter=0.3, hovertemplate="%{y:.0f} Mbps<br>%{text}")
    fig.update_layout(
        title="Throughput of each run", yaxis_title="Mbps", boxmode="group",
        yaxis_rangemode="tozero",
        xaxis=dict(categoryorder="array", categoryarray=[m[0] for m in metrics]),
    )
    return fig


def fig_bandwidth_boxes(groups: list[dict], points_key: str, title: str) -> go.Figure:
    """One boxplot per size bucket; paths overlay as colored traces, each
    pooling the transfers of all its runs."""
    sizes = sorted({p["bytes"] for g in groups for r in g["runs"]
                    for p in r.get(points_key) or []})
    size_labels = [fmt_bytes(s) for s in sizes]
    fig = go.Figure()
    for g in groups:
        by_size: dict[int, list[float]] = {s: [] for s in sizes}
        for r in g["runs"]:
            for p in r.get(points_key) or []:
                by_size[p["bytes"]].append(p["bps"] / 1e6)
        xs, ys = [], []
        for s in sizes:
            xs.extend([fmt_bytes(s)] * len(by_size[s]))
            ys.extend(by_size[s])
        fig.add_box(name=g["name"], x=xs, y=ys, boxpoints="all", jitter=0.3)
    fig.update_layout(
        title=title, yaxis_title="Mbps", boxmode="group",
        xaxis=dict(categoryorder="array", categoryarray=size_labels),
    )
    return fig


def fig_latency_boxes(groups: list[dict]) -> go.Figure:
    # Same ttfb samples the metrics table takes each run's median of, pooled
    # across the path's runs.
    buckets = [
        ("unloaded",        "idle"),
        ("during download", "download"),
        ("during upload",   "upload"),
    ]
    fig = go.Figure()
    for g in groups:
        xs, ys = [], []
        for label, kind in buckets:
            for r in g["runs"]:
                vals = ttfb_points(r, kind)
                xs.extend([label] * len(vals))
                ys.extend(vals)
        fig.add_box(name=g["name"], x=xs, y=ys, boxpoints="all", jitter=0.3)
    fig.update_layout(
        title="Latency", yaxis_title="ms",
        boxmode="group",
        xaxis=dict(categoryorder="array", categoryarray=[b[0] for b in buckets]),
    )
    return fig


# Light and dark colors, picked by the reader's system setting. The charts read
# the same custom properties (see CHART_SCRIPT), so this is the only place the
# colors live. The --series-* slots are one categorical palette stepped per
# mode (light steps for the white surface, dark steps for the dark one), in a
# fixed order that keeps adjacent boxes apart under color-vision deficiencies.
STYLE = """
:root {
  color-scheme: light dark;
  --bg: #ffffff; --ink: #222222; --ink-2: #555555;
  --rule: #eeeeee; --border: #cccccc; --th-bg: #f4f4f4;
  --card-border: #ddddee; --card-accent: #4a90d9; --card-bg: #fafcff;
  --code-bg: #eeeeff;
  --chart-ink: #191919; --chart-ink-2: #666666;
  --chart-grid: #e7e7e7; --chart-axis: #c2c2c2;
  --series-1: #257de0; --series-2: #f47230; --series-3: #00b894;
  --series-4: #f2a600; --series-5: #ee7fac; --series-6: #008a17;
  --series-7: #6a4ce2; --series-8: #ec4647;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #191919; --ink: #efefef; --ink-2: #9c9c9c;
    --rule: #303030; --border: #474747; --th-bg: #242424;
    --card-border: #353a44; --card-accent: #338ced; --card-bg: #1f2227;
    --code-bg: #2b2d3a;
    --chart-ink: #efefef; --chart-ink-2: #9c9c9c;
    --chart-grid: #303030; --chart-axis: #474747;
    --series-1: #338ced; --series-2: #e76624; --series-3: #00a888;
    --series-4: #d28e05; --series-5: #e24d8b; --series-6: #0aac23;
    --series-7: #9887ef; --series-8: #eb6263;
  }
  a:link { color: #6aabf1; }
  a:visited { color: #9887ef; }
}
body { font-family: system-ui, sans-serif; max-width: 1100px; margin: 2em auto;
       padding: 0 1em; line-height: 1.45; color: var(--ink);
       background: var(--bg); }
h1 { margin-bottom: 0; }
h2 { border-bottom: 2px solid var(--rule); padding-bottom: .2em; margin-top: 1.6em; }
table { border-collapse: collapse; margin: 1em 0; width: 100%; }
th, td { border: 1px solid var(--border); padding: 0.4em 0.8em; text-align: right; }
th:first-child, td:first-child { text-align: left; }
th { background: var(--th-bg); }
hr { border: none; border-top: 1px solid var(--border); margin: 2em 0; }
.note { color: var(--ink-2); font-size: .9em; max-width: 75ch; }
td .range { color: var(--ink-2); font-size: .82em; white-space: nowrap; }
details.run { border: 1px solid var(--card-border);
              border-left: 4px solid var(--card-accent);
              border-radius: 5px; padding: .4em 1.1em; margin: 1em 0;
              background: var(--card-bg); }
details.run summary { cursor: pointer; font-weight: 600; font-size: 1.1em;
                      margin: .2em 0; }
details.run p { margin: .5em 0 .6em; }
details.run dl { display: grid; grid-template-columns: max-content 1fr;
                gap: .15em 1.2em; margin: 0; }
details.run dt { font-weight: 600; color: var(--ink-2); }
details.run dd { margin: 0; font-family: ui-monospace, monospace; font-size: .92em; }
code { background: var(--code-bg); padding: 0 .25em; border-radius: 3px; }
"""

SERIES_SLOTS = 8  # number of --series-* custom properties in STYLE

# Draws the figures (FIGS, filled in by main) in the current theme's colors,
# and redraws them when the system switches between light and dark. Each path
# keeps its slot (trace i -> --series-(i+1)) in every chart and in both modes.
CHART_SCRIPT = """
const scheme = matchMedia('(prefers-color-scheme: dark)');
function chartTheme() {
  const css = getComputedStyle(document.documentElement);
  const v = name => css.getPropertyValue(name).trim();
  const series = [];
  for (let i = 1; i <= SERIES_SLOTS; i++) series.push(v('--series-' + i));
  return { series, bg: v('--bg'), ink: v('--chart-ink'), ink2: v('--chart-ink-2'),
           grid: v('--chart-grid'), axis: v('--chart-axis') };
}
function themedAxis(axis, t, grid) {
  return { ...axis, showgrid: grid, gridcolor: t.grid, showline: true,
           linecolor: t.axis, zeroline: false, ticks: '', tickcolor: t.axis,
           tickfont: { color: t.ink2 },
           title: { ...(axis && axis.title), font: { color: t.ink2 } } };
}
function drawCharts() {
  const t = chartTheme();
  for (const { id, fig } of FIGS) {
    const data = fig.data.map((trace, i) => {
      const color = t.series[i % t.series.length];
      return { ...trace, marker: { ...trace.marker, color },
               line: { ...trace.line, color } };
    });
    const l = fig.layout;
    const layout = {
      ...l,
      paper_bgcolor: t.bg, plot_bgcolor: t.bg,
      font: { family: 'system-ui, sans-serif', color: t.ink2 },
      title: { ...l.title, font: { color: t.ink } },
      legend: { ...l.legend, font: { color: t.ink2 } },
      hoverlabel: { bgcolor: t.bg, bordercolor: t.axis, font: { color: t.ink } },
      modebar: { bgcolor: 'rgba(0,0,0,0)', color: t.ink2, activecolor: t.ink },
      xaxis: themedAxis(l.xaxis, t, false),
      yaxis: themedAxis(l.yaxis, t, true),
    };
    Plotly.react(id, data, layout, { responsive: true });
  }
}
drawCharts();
scheme.addEventListener('change', drawCharts);
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("results", nargs="?", type=Path,
                        help="directory of JSON runs (default: the latest "
                             "results/<utc-timestamp>/)")
    results = parser.parse_args().results or latest_results()
    if results is None:
        raise SystemExit(f"no results/<utc-timestamp>/ directories in {RESULTS}/")
    runs = load_runs(results)
    if not runs:
        raise SystemExit(f"no JSON runs in {results}/")

    groups = group_runs(runs)

    figs = [
        fig_bandwidth_boxes(groups, "downloadBandwidthPoints", "Download by transfer size"),
        fig_bandwidth_boxes(groups, "uploadBandwidthPoints",   "Upload by transfer size"),
        fig_latency_boxes(groups),
        # Last: a sanity check
        fig_runs(groups),
    ]
    if len(groups) > SERIES_SLOTS:
        print(f"warning: {len(groups)} paths but only {SERIES_SLOTS} chart "
              "colors; paths past the 8th reuse colors (the legend still "
              "names them)", file=sys.stderr)
    # The figures are drawn by CHART_SCRIPT rather than plotly's own to_html
    # snippets, so they come up in the reader's theme on the first paint
    # instead of being restyled after.
    fig_json = json.dumps([
        {"id": f"chart-{i}", "fig": {"data": d["data"], "layout": d["layout"]}}
        for i, d in enumerate(json.loads(f.to_json()) for f in figs)
    ]).replace("</", "<\\/")
    graphs = [f"<div id='chart-{i}' style='height:450px'></div>"
              for i in range(len(figs))]
    chart_script = (
        f"<script>{get_plotlyjs()}</script>"
        f"<script>const FIGS = {fig_json}; const SERIES_SLOTS = {SERIES_SLOTS};"
        f"{CHART_SCRIPT}</script>"
    )

    html_out = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>firefox-driver report</title>"
        f"<style>{STYLE}</style></head><body>"
        "<h1>firefox-driver</h1>"
        "<p>firefox-driver drives "
        "Firefox to run the "
        "<a href='https://github.com/cloudflare/speedtest'>@cloudflare/speedtest</a> "
        "library against a self-hosted speed test server under different "
        "connection paths, both directly and through Firefox's in-browser IP "
        "protection proxy (pointed at a self-hosted proxy), and records "
        "throughput, latency, and jitter. Each section below is one path, "
        "measured over one or more runs; it explains how Firefox reached the "
        "proxy "
        "(<a href='https://www.rfc-editor.org/rfc/rfc9113'>HTTP/2</a> vs "
        "<a href='https://www.rfc-editor.org/rfc/rfc9114'>HTTP/3</a>), how the "
        "proxy reached the origin "
        "(<a href='https://www.rfc-editor.org/rfc/rfc9110#section-9.3.6'>CONNECT</a> "
        "vs <a href='https://www.rfc-editor.org/rfc/rfc9298'>MASQUE connect-udp</a>), "
        "and the HTTP version negotiated with the origin.</p>"
        f"<h2>Connection paths compared ({len(groups)}"
        f"{f', {len(runs)} runs' if len(runs) > len(groups) else ''})</h2>"
        + run_sections(groups)
        + "<hr>" + metrics_table(groups)
        + loss_table(groups)
        + "<p class='note'>Why some sizes/paths have no box below: (1) download "
        "and upload measure different transfer-size sets (download 100 kB to "
        "250 MB, upload 100 kB to 50 MB), so a size in one chart need not appear "
        "in the other; (2) the speed test library caps the time spent per "
        "transfer size and adaptively skips the larger sizes once its running "
        "bandwidth estimate says they would exceed that budget, so slower paths "
        "(most visibly MASQUE) collect no samples for the big sizes, and even "
        "fast paths sometimes drop the very largest. With several runs per path, "
        "each box pools the transfers of all of them.</p>"
        + "".join(graphs)
        + chart_script
        + "</body></html>"
    )
    report = results / "report.html"
    report.write_text(html_out)
    print(f"wrote {report}")


if __name__ == "__main__":
    main()
