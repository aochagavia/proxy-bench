#!/usr/bin/env python3
"""Simulated network for the benchmark: network namespaces joined by veth links, with netem delay on each link.

    netsim/netsim.py apply SCENARIO   # create the topology if needed, then set the delays of SCENARIO
    netsim/netsim.py down             # remove everything
    netsim/netsim.py status           # the active scenario and the delay on each link end
    netsim/netsim.py list             # the scenarios in netsim/scenarios/

SCENARIO is the name of a file in netsim/scenarios/ (without .json) or a path to one. `apply` and `down` re-run
themselves with sudo.

Topology. Firefox and the driver stay in the root namespace, and each program gets its own:

    root (Firefox, test page)     198.18.1.1 ──firefox-proxy── 198.18.1.2  pb-proxy (connect-proxy)
                                  198.18.1.1 ──firefox-server─ 198.18.2.2  pb-server (speedtest-server)
    pb-proxy (connect-proxy)      198.18.1.2 ──proxy-server─── 198.18.2.2  pb-server

Each namespace's address sits on its loopback interface, and a /32 route per peer picks the link. So direct runs
take the firefox-server link, and proxied runs take firefox-proxy and then proxy-server. The links have a
1500-byte MTU and keep their offloads (TSO/GSO).

A scenario gives each link a one-way delay, applied by netem in both directions (so a link's RTT is twice its
delay):

    {"description": "...",
     "links": {"firefox-proxy": {"delay_ms": 10}, "proxy-server": {"delay_ms": 15}, "firefox-server": {"delay_ms": 25}}}

The active scenario is stored in the alias of the root's end of the firefox-proxy link, so it goes away with the
topology. `active()` reads it back for the results, without root.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

SCENARIOS = Path(__file__).resolve().parent / "scenarios"
ROOT_NS = None  # the namespace Firefox runs in
FIREFOX, PROXY, SERVER = "198.18.1.1", "198.18.1.2", "198.18.2.2"
NAMESPACES = {"pb-proxy": PROXY, "pb-server": SERVER}
# link name -> ((namespace, interface), (namespace, interface)); interface names are at most 15 characters
LINKS = {
    "firefox-proxy": ((ROOT_NS, "pb-fx-px"), ("pb-proxy", "pb-px-fx")),
    "proxy-server": (("pb-proxy", "pb-px-sv"), ("pb-server", "pb-sv-px")),
    "firefox-server": ((ROOT_NS, "pb-fx-sv"), ("pb-server", "pb-sv-fx")),
}
ADDRESS = {ROOT_NS: FIREFOX, **NAMESPACES}
MTU = 1500
# netem's queue, in packets (or GSO batches). The default of 1000 overflows at a few Gbit/s with tens of ms of delay.
NETEM_LIMIT = 100000
# TCP buffer limits for the program namespaces (min, default, max). The stock 4 MB send buffer caps a TCP sender at
# about 1 Gbit/s at 20 ms RTT. Real servers raise it, so the proxy and server do too. Firefox's side (the root
# namespace) keeps the host's settings.
SYSCTLS = {
    "net.ipv4.tcp_rmem": "4096 131072 67108864",
    "net.ipv4.tcp_wmem": "4096 16384 67108864",
}
STATE_IFACE = LINKS["firefox-proxy"][0][1]


def run(*cmd: str, ns: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    if ns is not None:
        cmd = ("ip", "netns", "exec", ns, *cmd)
    return subprocess.run(cmd, check=check, text=True, capture_output=True)


def ip(*args: str, ns: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return run("ip", *(("-n", ns) if ns else ()), *args, check=check)


def load_scenario(arg: str) -> tuple[str, dict]:
    path = Path(arg)
    if not path.suffix and not path.exists():
        path = SCENARIOS / f"{arg}.json"
    if not path.is_file():
        sys.exit(f"no scenario {arg!r} (see `{sys.argv[0]} list`)")
    try:
        scenario = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        sys.exit(f"{path}: {e}")
    links = scenario.get("links")
    if not isinstance(links, dict) or set(links) != set(LINKS):
        sys.exit(f"{path}: `links` must have exactly these links: {', '.join(LINKS)}")
    for name, link in links.items():
        if not isinstance(link, dict) or set(link) != {"delay_ms"}:
            sys.exit(f"{path}: link {name} must be an object with just `delay_ms`")
        d = link["delay_ms"]
        if isinstance(d, bool) or not isinstance(d, (int, float)) or d < 0:
            sys.exit(f"{path}: link {name}: `delay_ms` must be a number >= 0")
    unknown = set(scenario) - {"description", "links"}
    if unknown:
        sys.exit(f"{path}: unknown keys {', '.join(sorted(unknown))}")
    return path.stem, scenario


# --- privileged commands ----------------------------------------------------------------------------------------------


def topology_present() -> bool:
    if any(not Path(f"/run/netns/{ns}").exists() for ns in NAMESPACES):
        return False
    return all(ip("link", "show", "dev", iface, ns=ns, check=False).returncode == 0
               for ends in LINKS.values() for ns, iface in ends)


def create_topology() -> None:
    # The pre-namespace setup put all three addresses on the root's loopback interface. The proxy's and server's
    # must go, or the root would deliver their traffic locally instead of over the links.
    for addr in (PROXY, SERVER):
        ip("addr", "del", f"{addr}/32", "dev", "lo", check=False)
    if ip("-4", "-o", "addr", "show", "dev", "lo").stdout.find(f" {FIREFOX}/32 ") < 0:
        ip("addr", "add", f"{FIREFOX}/32", "dev", "lo")
    for ns, addr in NAMESPACES.items():
        ip("netns", "add", ns)
        ip("link", "set", "lo", "up", ns=ns)
        ip("addr", "add", f"{addr}/32", "dev", "lo", ns=ns)
        for key, value in SYSCTLS.items():
            run("sysctl", "-q", "-w", f"{key}={value}", ns=ns)
    for (ns_a, if_a), (ns_b, if_b) in LINKS.values():
        ip("link", "add", if_a, "mtu", str(MTU), "type", "veth", "peer", "name", if_b, "mtu", str(MTU), ns=ns_a)
        ip("link", "set", if_b, "netns", ns_b, ns=ns_a)
        for (ns, iface), peer_ns in (((ns_a, if_a), ns_b), ((ns_b, if_b), ns_a)):
            ip("link", "set", iface, "up", ns=ns)
            ip("route", "add", f"{ADDRESS[peer_ns]}/32", "dev", iface, "src", ADDRESS[ns], ns=ns)


def remove_topology() -> None:
    # Deleting a namespace deletes its veth ends, which takes the peers in the root, and their routes, with them
    for ns in NAMESPACES:
        if Path(f"/run/netns/{ns}").exists():
            ip("netns", "del", ns)
    for (ns, iface), _ in LINKS.values():
        if ns is ROOT_NS:
            ip("link", "del", iface, check=False)
    for addr in (FIREFOX, PROXY, SERVER):
        ip("addr", "del", f"{addr}/32", "dev", "lo", check=False)


def set_delays(name: str, scenario: dict) -> None:
    for link, ends in LINKS.items():
        delay_us = round(scenario["links"][link]["delay_ms"] * 1000)
        for ns, iface in ends:
            run("tc", *(("-n", ns) if ns else ()), "qdisc", "replace", "dev", iface, "root",
                "netem", "delay", f"{delay_us}us", "limit", str(NETEM_LIMIT))
    state = {"name": name, "links": scenario["links"]}
    ip("link", "set", "dev", STATE_IFACE, "alias", json.dumps(state, separators=(",", ":")))


def as_root() -> None:
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, *sys.argv])


# --- unprivileged queries ---------------------------------------------------------------------------------------------


def netem_delay_ms(iface: str, ns: str | None = None) -> float | None:
    """The delay of the netem qdisc on `iface`, or None if it has none. Namespaces other than the root need root."""
    p = run("tc", *(("-n", ns) if ns else ()), "-j", "qdisc", "show", "dev", iface, check=False)
    if p.returncode != 0:
        return None
    for q in json.loads(p.stdout or "[]"):
        if q.get("kind") == "netem" and q.get("root"):
            delay = (q.get("options") or {}).get("delay") or {}
            return round(delay.get("delay", 0) * 1000, 3)
    return None


def active() -> dict | None:
    """The active scenario ({"name", "links"}), or None if the topology is down. Checks the delays on the link ends
    in the root namespace (the others need root to read) against the stored scenario, and adds `mismatch` if they
    differ, e.g. after a manual `tc` change."""
    p = run("ip", "-j", "link", "show", "dev", STATE_IFACE, check=False)
    if p.returncode != 0:
        return None
    alias = (json.loads(p.stdout or "[{}]")[0]).get("ifalias")
    try:
        state = json.loads(alias) if alias else None
    except json.JSONDecodeError:
        state = None
    if not state:
        return {"name": None, "links": None, "mismatch": "the topology is up, but no scenario was applied"}
    for link, ends in LINKS.items():
        for ns, iface in ends:
            if ns is ROOT_NS:
                actual = netem_delay_ms(iface)
                expected = state["links"][link]["delay_ms"]
                if actual is None or abs(actual - expected) > 0.001:
                    state["mismatch"] = f"{iface} has a delay of {actual} ms, the scenario says {expected} ms"
    return state


def describe(state: dict | None) -> str:
    """One line for the console, e.g. `realistic (firefox-proxy 10 ms, proxy-server 15 ms, firefox-server 25 ms)`."""
    if state is None:
        return "none (netsim is down)"
    if not state.get("links"):
        return f"unknown ({state.get('mismatch')})"
    delays = ", ".join(f"{link} {state['links'][link]['delay_ms']:g} ms" for link in LINKS)
    text = f"{state['name']} ({delays}, one way)"
    return text + (f" [MISMATCH: {state['mismatch']}]" if state.get("mismatch") else "")


# --- CLI --------------------------------------------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_apply = sub.add_parser("apply", help="create the topology if needed and set a scenario's delays")
    p_apply.add_argument("scenario", help="name in netsim/scenarios/ or path to a .json file")
    sub.add_parser("down", help="remove the namespaces, links and addresses")
    sub.add_parser("status", help="show the active scenario and the delay on each link end")
    sub.add_parser("list", help="list the scenarios")
    args = parser.parse_args()

    if args.cmd == "list":
        for path in sorted(SCENARIOS.glob("*.json")):
            name, scenario = load_scenario(str(path))
            print(f"{name:12} {scenario.get('description', '')}")
    elif args.cmd == "apply":
        name, scenario = load_scenario(args.scenario)  # validate before asking for a password
        as_root()
        if not topology_present():
            remove_topology()  # clear any half-built leftovers
            create_topology()
        set_delays(name, scenario)
        print(f"netsim: {describe(active())}")
    elif args.cmd == "down":
        as_root()
        remove_topology()
        print("netsim: down")
    elif args.cmd == "status":
        state = active()
        print(f"scenario: {describe(state)}")
        if state is not None:
            for link, ends in LINKS.items():
                for ns, iface in ends:
                    d = netem_delay_ms(iface, ns)
                    where = ns or "root"
                    print(f"  {link:15} {where:9} {iface:9} "
                          + (f"{d:g} ms" if d is not None else "? (needs root)" if ns else "no netem"))


if __name__ == "__main__":
    main()
