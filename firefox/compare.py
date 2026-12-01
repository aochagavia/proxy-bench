"""Compare the runs in two result directories, config by config.

Usage: `uv run compare.py A B` (e.g. `results/20261127T124409Z results/try`).
Reports, per config and metric, each side's median and range across runs and
the change from A to B.

The unit is the run: each result JSON is one data point. The transfers inside
a run are not independent of each other, so pooling them would make the
comparison look more certain than it is. Record several runs per side
(`main.py --matrix --repeat 5`). One run of a config sits up to ~5-10% from
that build's mean, so a single run per side can't tell a small change from
noise.

A difference counts as real when the two sides' ranges don't overlap. With 5
runs per side that matches a two-sided Mann-Whitney U test at p < 0.01; with 3
per side it is only p = 0.1, so treat that as a hint. Below 3 runs per side no
verdict is given.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

from facts import run_facts, short_name
from report import build_name, scenario_name, ttfb_points

MIN_RUNS_FOR_VERDICT = 3

# The TCP paths barely touch the HTTP/3 code the experiments change, so they
# act as a control: if they move between the sides, the machine (load, CPU
# frequency, server build) changed too, and the other differences are suspect.
CONTROL_CONFIGS = ("1-direct-h1h2", "3-proxy-h2connect")
CONTROL_TOLERANCE = 0.05


# name, how to read it off a run, scale, unit, decimals, whether higher is
# better. Latency is the median ttfb of the run's pings, as in the report; a
# run whose transfers were all too short to count as load has none.
METRICS = [
    ("Download", lambda r: (r.get("summary") or {}).get("download"), 1e6, "Mbps", 0, True),
    ("Upload", lambda r: (r.get("summary") or {}).get("upload"), 1e6, "Mbps", 0, True),
    ("Latency idle", lambda r: median_or_none(ttfb_points(r, "idle")), 1, "ms", 1, False),
    ("Latency ↓load", lambda r: median_or_none(ttfb_points(r, "download")), 1, "ms", 1, False),
    ("Latency ↑load", lambda r: median_or_none(ttfb_points(r, "upload")), 1, "ms", 1, False),
]


def median_or_none(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


def load_side(path: Path) -> dict[str, list[dict]]:
    """Runs in `path`, grouped by config label (by connection path for runs
    made outside --matrix, which have no label)."""
    runs: dict[str, list[dict]] = defaultdict(list)
    for p in sorted(path.glob("*.json")):
        if p.name.endswith(".profile.json"):
            continue
        r = json.loads(p.read_text())
        runs[r.get("config") or short_name(run_facts(r))].append(r)
    if not runs:
        sys.exit(f"no result JSONs in {path}/")
    return runs


def build_label(runs: dict[str, list[dict]]) -> str:
    """The Firefox build(s) a side ran on."""
    return "; ".join(sorted({build_name(r) for rs in runs.values() for r in rs}))


def scenario_label(runs: dict[str, list[dict]]) -> str:
    """The network scenario(s) a side ran in."""
    return "; ".join(sorted({scenario_name(r) for rs in runs.values() for r in rs}))


def verdict(a: list[float], b: list[float], higher_is_better: bool) -> str:
    if min(len(a), len(b)) < MIN_RUNS_FOR_VERDICT:
        return (f"too few runs ({len(a)}/{len(b)} with data, need "
                f"{MIN_RUNS_FOR_VERDICT}+ per side)")
    if max(a) < min(b) or max(b) < min(a):
        b_higher = min(b) > max(a)
        return "B better" if b_higher == higher_is_better else "B worse"
    return "no clear change (ranges overlap)"


def fmt_side(vals: list[float], scale: float, decimals: int) -> str:
    vs = [v / scale for v in vals]
    med = statistics.median(vs)
    if len(vs) == 1:
        return f"{med:.{decimals}f}"
    return f"{med:.{decimals}f} [{min(vs):.{decimals}f}–{max(vs):.{decimals}f}]"


def change(a: list[float], b: list[float]) -> float | None:
    ma, mb = statistics.median(a), statistics.median(b)
    return None if ma == 0 else mb / ma - 1


def table(rows: list[list[str]], header: list[str]) -> str:
    widths = [max(len(x) for x in col) for col in zip(header, *rows)]
    line = lambda cells: "  ".join(  # noqa: E731
        c.ljust(w) if i == 0 else c.rjust(w) if i < len(cells) - 1 else c
        for i, (c, w) in enumerate(zip(cells, widths)))
    return "\n".join([line(header), line(["-" * w for w in widths])]
                     + [line(r) for r in rows])


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog="Medians are across runs; [min–max] is the range across runs.")
    parser.add_argument("a", type=Path, help="baseline result directory")
    parser.add_argument("b", type=Path, help="result directory to compare to A")
    args = parser.parse_args()

    side_a, side_b = load_side(args.a), load_side(args.b)
    print(f"A: {args.a}  ({build_label(side_a)}; network: {scenario_label(side_a)})")
    print(f"B: {args.b}  ({build_label(side_b)}; network: {scenario_label(side_b)})")
    if scenario_label(side_a) != scenario_label(side_b):
        print("warning: the sides ran in different network scenarios, so the "
              "differences below are not (only) the builds'")

    configs = sorted(set(side_a) & set(side_b))
    for only, side in ((set(side_a) - set(side_b), "A"),
                       (set(side_b) - set(side_a), "B")):
        if only:
            print(f"only in {side}, skipped: {', '.join(sorted(only))}")

    # Comparing different connection paths would be meaningless, so check the
    # protocols each run actually negotiated, not just the label it ran under.
    paths = {}
    for c in configs:
        seen = {short_name(run_facts(r)) for r in side_a[c] + side_b[c]}
        paths[c] = seen
        if len(seen) > 1:
            print(f"WARNING {c}: runs took different paths: {'; '.join(sorted(seen))}")

    print("\nRuns per config: " + ", ".join(
        f"{c} {len(side_a[c])}/{len(side_b[c])}" for c in configs) + " (A/B)")

    deltas: dict[tuple[str, str], tuple[float | None, list, list]] = {}
    for name, get, scale, unit, decimals, higher_is_better in METRICS:
        rows = []
        for c in configs:
            a = [v for v in map(get, side_a[c]) if v is not None]
            b = [v for v in map(get, side_b[c]) if v is not None]
            if not a or not b:
                continue
            d = change(a, b)
            deltas[(name, c)] = (d, a, b)
            rows.append([c, fmt_side(a, scale, decimals),
                         fmt_side(b, scale, decimals),
                         "-" if d is None else f"{d:+.0%}",
                         verdict(a, b, higher_is_better)])
        if rows:
            print(f"\n{name} ({unit}, {'higher' if higher_is_better else 'lower'}"
                  " is better)")
            print(table(rows, ["config", "A", "B", "change", "verdict"]))

    # Latency sits at Firefox's ~1 ms timer resolution on a local server, so
    # small latency changes are rounding, not signal.
    print("\nNote: latencies near 0-3 ms are at the browser's timer resolution.")

    moved = []
    for c in CONTROL_CONFIGS:
        for name in ("Download", "Upload"):
            d, a, b = deltas.get((name, c), (None, [], []))
            if d is not None and abs(d) > CONTROL_TOLERANCE \
                    and not verdict(a, b, True).startswith("no clear"):
                moved.append(f"{c} {name.lower()} {d:+.0%}")
    present = [c for c in CONTROL_CONFIGS if c in configs]
    if scenario_label(side_a) != scenario_label(side_b):
        # The TCP paths are expected to move with the network, so they can't
        # tell whether the machine changed too.
        if present:
            print("\nNo control check: the sides ran in different network "
                  "scenarios, so the TCP-only paths are expected to differ.")
    elif moved:
        print("\nCONTROL MOVED: the TCP-only paths changed between the sides ("
              + ", ".join(moved) + "). The machine or the server likely "
              "changed too, so treat the other differences with suspicion.")
    elif present:
        print(f"\nControl OK: the TCP-only paths ({', '.join(present)}) are "
              f"within {CONTROL_TOLERANCE:.0%} or within noise.")


if __name__ == "__main__":
    main()
