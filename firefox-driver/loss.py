"""Packet loss measurement for one run, stored in the result as `loss`.

Loss is detected by whoever sends the lost packet, so each direction is measured
on its sending side:

  - Firefox (upload): neqo's counters for its HTTP/3 connections (from
    nsIDashboard), and `ss -tin` for its TCP connections.
  - The speed test server and the proxy (download, and the proxy's upload to
    the server over CONNECT): quicly's counters for the HTTP/3 connections
    they accept, and the kernel's tcp_info for their TCP connections, from
    their stats listener (GET /__stats on a unix socket, see
    ../server/src/common.h).
  - The kernel: counter differences, before vs. after the run, for each network
    namespace (UDP buffer errors, TCP retransmissions, veth and netem drops).
    These show where drops happen. Note that the UDP and link counters count
    skbs, and with GSO and GRO an skb is a batch of up to tens of packets (e.g.
    one of Firefox's RcvbufErrors can stand for 8 lost QUIC packets; h2o
    doesn't use UDP GRO, so the proxy's and server's stand for one each), so
    packet counts come from the transports. The TCP counters count segments,
    but RetransSegs includes spurious retransmissions and tail loss probes.

`packets_lost` excludes spurious losses (packets declared lost but acknowledged
later, or retransmissions the peer reported as duplicates), which are counted
in `packets_spurious`. For Firefox's TCP connections it is a lower bound: `ss`
only sees the connections still open at the end of the run.

The result has two parts:

    "loss": {
      "kernel": {"firefox": {...}, "proxy": {...}, "server": {...}},
      "connections": [{"measured_by", "source", "transport", "peer",
                       "hops", "direction", "packets_sent", "packets_lost",
                       "packets_spurious", "raw"}, ...],
      "errors": [...]   # only if something could not be measured
    }

`hops` are the netsim links (../netsim) the connection's packets cross, and
`direction` the transfer direction whose loss `packets_lost` counts (the one
in which `measured_by` sends the data). The counters are totals for the whole
run (Firefox's start, the Alt-Svc priming, and all of the speed test's phases).

Nothing here needs root: the server and proxy run as the calling user (see
../server/scripts/_run-common.sh), so their namespaces' counters are readable
from /proc/<pid>/net/. Measurement problems are recorded in `errors` rather
than failing the run.

The stats listeners are unix sockets, so the requests to them stay off the
netsim links and don't add to the counters measured.
"""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "netsim"))
import netsim  # noqa: E402

PROGRAMS = {"proxy": netsim.PROXY, "server": netsim.SERVER}
# The stats listeners' unix sockets: STATS_SOCKET in ../server/src/connect_proxy.c
# and ../server/src/speedtest_server.c
STATS_SOCKETS = {"proxy": "/tmp/proxy-bench-connect-proxy-stats.sock",
                 "server": "/tmp/proxy-bench-speedtest-server-stats.sock"}
# How long to wait after Firefox quits for the server and proxy to see its
# QUIC connections close (Firefox sends CONNECTION_CLOSE when it shuts down).
# Kept short: Firefox leaves some connection open in most runs, so this
# usually runs out.
CLOSE_TIMEOUT_S = 1.0

# The kernel counters kept, by /proc/net/{snmp,netstat} section
SNMP_COUNTERS = {
    "Udp": ["InDatagrams", "OutDatagrams", "InErrors", "RcvbufErrors",
            "SndbufErrors", "NoPorts"],
    "Tcp": ["OutSegs", "RetransSegs", "InErrs"],
    "TcpExt": ["TCPLostRetransmit", "TCPSackRecovery", "TCPTimeouts",
               "TCPDSACKRecv", "TCPOFOQueue"],
}
LINK_COUNTERS = ["rx_packets", "rx_dropped", "tx_packets", "tx_dropped"]
# The interfaces in each namespace, from netsim's topology
NS_INTERFACES = {
    who: [iface for ends in netsim.LINKS.values() for ns, iface in ends
          if ns == ns_name]
    for who, ns_name in (("firefox", netsim.ROOT_NS), ("proxy", "pb-proxy"),
                         ("server", "pb-server"))
}

# The Firefox side of each HTTP/3 connection, from Necko's dashboard. host and
# port are the connection entry's origin: the proxy for the hop to the proxy,
# the server for the origin connection (direct, or tunneled through MASQUE).
DASHBOARD_JS = """
const done = arguments[arguments.length - 1];
try {
  Cc['@mozilla.org/network/dashboard;1'].getService(Ci.nsIDashboard)
    .requestHttp3ConnectionStats(data => done({connections: data.connections || []}));
} catch (e) {
  done({error: String(e)});
}
"""


# --- kernel counters ----------------------------------------------------------


def _read_proc_counters(path: Path) -> dict[str, dict[str, int]]:
    """/proc/net/snmp and /proc/net/netstat: pairs of `Section: names` and
    `Section: values` lines."""
    out: dict[str, dict[str, int]] = {}
    lines = path.read_text().splitlines()
    for names, values in zip(lines[::2], lines[1::2]):
        section, _, names = names.partition(":")
        out[section] = dict(zip(names.split(), map(int, values.partition(":")[2].split())))
    return out


def _read_dev(path: Path) -> dict[str, dict[str, int]]:
    """/proc/net/dev: per-interface packet and drop counters."""
    out = {}
    for line in path.read_text().splitlines()[2:]:
        iface, _, fields = line.partition(":")
        v = [int(x) for x in fields.split()]
        out[iface.strip()] = {"rx_packets": v[1], "rx_dropped": v[3],
                              "tx_packets": v[9], "tx_dropped": v[11]}
    return out


def _netem_drops(iface: str) -> int | None:
    """Drops by the netem qdisc on `iface`, for the root namespace only (the
    others need root to read)."""
    p = subprocess.run(["tc", "-s", "-j", "qdisc", "show", "dev", iface],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None
    for q in json.loads(p.stdout or "[]"):
        if q.get("kind") == "netem" and q.get("root"):
            return q.get("drops")
    return None


def kernel_snapshot(who: str, pid: int | str) -> dict:
    """The counters of one namespace, seen through the process `pid` ("self"
    for our own, the root namespace)."""
    net = Path(f"/proc/{pid}/net")
    snmp = {**_read_proc_counters(net / "snmp"), **_read_proc_counters(net / "netstat")}
    out = {"counters": {sec: {k: snmp.get(sec, {}).get(k) for k in keys}
                        for sec, keys in SNMP_COUNTERS.items()}}
    dev = _read_dev(net / "dev")
    links = {}
    for iface in NS_INTERFACES[who]:
        link = dict(dev.get(iface) or {})
        if who == "firefox":
            link["netem_dropped"] = _netem_drops(iface)
        links[iface] = link
    out["links"] = links
    return out


def _diff(after, before):
    if isinstance(after, dict):
        return {k: _diff(v, (before or {}).get(k)) for k, v in after.items()}
    if isinstance(after, int) and isinstance(before, int):
        return after - before
    return None


# --- the server's and proxy's connections ------------------------------------


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 over a unix socket (the host is only used for the Host header)."""

    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def fetch_program_stats(who: str, since: int | None = None) -> dict:
    conn = _UnixHTTPConnection(STATS_SOCKETS[who], timeout=5)
    try:
        conn.request("GET", "/__stats" + (f"?since={since}" if since is not None else ""))
        resp = conn.getresponse()
        if resp.status != 200:
            raise RuntimeError(f"GET /__stats on {STATS_SOCKETS[who]}: HTTP {resp.status}")
        return json.load(resp)
    finally:
        conn.close()


def _peer_ip(peer: str) -> str:
    return peer.rpartition(":")[0].strip("[]")


def _hops(a: str, b: str, *, proxied: bool) -> list[str]:
    """The netsim links between the addresses a and b. A Firefox <-> server
    connection is tunneled through the proxy when the run is proxied."""
    ends = {a, b}
    if ends == {netsim.FIREFOX, netsim.PROXY}:
        return ["firefox-proxy"]
    if ends == {netsim.PROXY, netsim.SERVER}:
        return ["proxy-server"]
    if ends == {netsim.FIREFOX, netsim.SERVER}:
        return ["firefox-proxy", "proxy-server"] if proxied else ["firefox-server"]
    return []


def _program_connection(who: str, conn: dict, *, proxied: bool) -> dict:
    """One of the server's or proxy's connections (see /__stats in
    ../server/src/common.h): quicly's counters for QUIC, tcp_info for TCP."""
    stats = conn.get("stats") or {}
    peer = _peer_ip(conn.get("peer", ""))
    me = PROGRAMS[who]
    if conn.get("transport") == "tcp":
        # Accepted connections carry downloads, to Firefox or (over CONNECT)
        # to the proxy, and the proxy's outgoing ones to the server carry
        # uploads. TCP ends at the proxy, so each connection crosses one hop.
        # tcp_info's `lost` is only what is currently considered lost, so the
        # total retransmissions stand for the losses, minus dsack_dups, the
        # ones the peer reported as spurious.
        retrans = stats.get("total_retrans")
        spurious = min(stats.get("dsack_dups") or 0, retrans or 0)
        # On proxied runs, the proxy also connects to the driver's test page
        # (on Firefox's address), which isn't part of the speed test: no hops
        # leaves it out of direction_loss.
        speedtest = not conn.get("outgoing") or peer == netsim.SERVER
        return {
            "measured_by": who, "source": "tcp_info", "transport": "tcp",
            "peer": conn.get("peer"),
            "hops": _hops(me, peer, proxied=proxied) if speedtest else [],
            "direction": "upload" if conn.get("outgoing") else "download",
            "packets_sent": stats.get("data_segs_out"),
            "packets_lost": retrans - spurious if retrans is not None else None,
            "packets_spurious": spurious,
            "open": conn.get("open"),
            "raw": stats,
        }
    # The server's only QUIC peer through the proxy is the MASQUE inner
    # connection, which runs end to end: Firefox's packets reach it from the
    # proxy's address, as the proxy relays them over plain UDP.
    if who == "server" and peer == netsim.PROXY:
        hops = _hops(netsim.FIREFOX, netsim.SERVER, proxied=True)
    else:
        hops = _hops(me, peer, proxied=proxied)
    # Only accepted QUIC connections are tracked, whose peer is Firefox (or
    # the proxy relaying MASQUE), so the server and the proxy send downloads
    lost, spurious = stats.get("num-packets.lost"), stats.get("num-packets.late-acked")
    return {
        "measured_by": who, "source": "quicly", "transport": "quic",
        "peer": conn.get("peer"), "hops": hops, "direction": "download",
        "packets_sent": stats.get("num-packets.sent"),
        # quicly's `lost` includes the spurious losses, counted in `late-acked`
        "packets_lost": lost - (spurious or 0) if lost is not None else None,
        "packets_spurious": spurious,
        "open": conn.get("open"),
        "raw": stats,
    }


# --- Firefox's connections ----------------------------------------------------


def _parse_ss(text: str) -> list[dict]:
    """`ss -tinH`: a line per socket (Recv-Q, Send-Q, local, peer), followed by
    an indented line of `key:value` and `key value` tcp_info fields."""
    out = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            cols = line.split()
            out.append({"local": cols[2], "peer": cols[3], "info": {}})
            continue
        if not out:
            continue
        info = out[-1]["info"]
        tokens = line.split()
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            key, sep, value = tok.partition(":")
            if sep:
                info[key] = value
            elif tok in ("send", "pacing_rate", "delivery_rate") and i + 1 < len(tokens):
                info[tok] = tokens[i + 1]
                i += 1
            else:
                info[tok] = True
            i += 1
    return out


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def firefox_tcp_connections(*, proxied: bool) -> list[dict]:
    p = subprocess.run(
        ["ss", "-tinH", "state", "established",
         "(", "dst", netsim.PROXY, "or", "dst", netsim.SERVER, ")"],
        capture_output=True, text=True, check=True)
    out = []
    for s in _parse_ss(p.stdout):
        info = s["info"]
        # retrans:CURRENT/TOTAL. tcp_info's `lost` is only what is currently
        # considered lost, so the total retransmissions stand for the losses,
        # minus dsack_dups, the ones the peer reported as spurious. ss leaves
        # out both fields when they are zero.
        total_retrans = _int((info.get("retrans") or "0/0").partition("/")[2]) or 0
        spurious = min(_int(info.get("dsack_dups")) or 0, total_retrans)
        out.append({
            "measured_by": "firefox", "source": "ss", "transport": "tcp",
            "local": s["local"], "peer": s["peer"],
            "hops": _hops(netsim.FIREFOX, _peer_ip(s["peer"]), proxied=proxied),
            "direction": "upload",
            "packets_sent": _int(info.get("data_segs_out")),
            "packets_lost": total_retrans - spurious,
            "packets_spurious": spurious,
            "raw": info,
        })
    return out


def firefox_quic_connections(driver, *, proxied: bool) -> list[dict]:
    driver.set_script_timeout(10)
    with driver.context(driver.CONTEXT_CHROME):
        data = driver.execute_async_script(DASHBOARD_JS)
    if data.get("error"):
        raise RuntimeError(f"nsIDashboard: {data['error']}")
    out = []
    for entry in data["connections"]:
        # Necko files the connection to an HTTPS proxy under a wildcard `*:0`
        # entry (nsHttpConnectionInfo::CreateWildCard)
        host = netsim.PROXY if entry["host"] == "*" and proxied else entry["host"]
        for stats in entry.get("stats") or []:
            out.append({
                "measured_by": "firefox", "source": "neqo", "transport": "quic",
                "peer": f"{entry['host']}:{entry['port']}",
                "hops": _hops(netsim.FIREFOX, host, proxied=proxied),
                "direction": "upload",
                "packets_sent": stats.get("packetsTx"),
                # neqo's `lost` already excludes the spurious losses, which it
                # subtracts as they are acknowledged and counts in `lateAck`
                "packets_lost": stats.get("lost"),
                "packets_spurious": stats.get("lateAck"),
                "raw": stats,
            })
    return out


# --- a run --------------------------------------------------------------------


class LossProbe:
    """Measures one run: create it before Firefox starts, call
    `snapshot_firefox` once the speed test is done (Firefox's connections are
    only visible while they are open), and `finish` after Firefox quits."""

    def __init__(self, *, proxied: bool):
        self.proxied = proxied
        self.errors: list[str] = []
        self.firefox_conns: list[dict] = []
        self.next_ids: dict[str, int] = {}
        self.pids: dict[str, int | str] = {"firefox": "self"}
        for who in PROGRAMS:
            try:
                # just the header: no connection has an id above the maximum
                stats = fetch_program_stats(who, since=2**64 - 1)
                self.next_ids[who] = stats["next_id"]
                self.pids[who] = stats["pid"]
            except Exception as e:
                self.errors.append(f"{who} stats: {e}")
        self.kernel_before = self._kernel()

    def _kernel(self) -> dict:
        out = {}
        for who, pid in self.pids.items():
            try:
                out[who] = kernel_snapshot(who, pid)
            except Exception as e:
                self.errors.append(f"{who} kernel counters: {e}")
        return out

    def snapshot_firefox(self, driver) -> None:
        for name, fn in (("Firefox HTTP/3 stats", lambda: firefox_quic_connections(driver, proxied=self.proxied)),
                         ("Firefox TCP stats", lambda: firefox_tcp_connections(proxied=self.proxied))):
            try:
                self.firefox_conns += fn()
            except Exception as e:
                self.errors.append(f"{name}: {e}")

    def _program_connections(self) -> list[dict]:
        """The run's QUIC connections at the server and proxy, once they have
        closed. Firefox doesn't always close its connections when it quits, so
        after CLOSE_TIMEOUT_S, the ones still open (`open`) are reported with
        their counters so far, which are complete as there's no traffic left."""
        conns: dict[str, list[dict]] = {}
        pending = dict(self.next_ids)
        deadline = time.monotonic() + CLOSE_TIMEOUT_S
        while pending:
            for who, next_id in list(pending.items()):
                try:
                    conns[who] = fetch_program_stats(who, since=next_id - 1)["connections"]
                except Exception as e:
                    self.errors.append(f"{who} stats: {e}")
                    del pending[who]
                    continue
                if not any(c.get("open") for c in conns[who]):
                    del pending[who]
            if pending and time.monotonic() > deadline:
                break
            if pending:
                time.sleep(0.1)
        return [_program_connection(who, c, proxied=self.proxied)
                for who, cs in conns.items() for c in cs]

    def finish(self) -> dict:
        connections = self.firefox_conns + self._program_connections()
        after = self._kernel()
        kernel = {}
        for who, snap in after.items():
            if who in self.kernel_before:
                kernel[who] = {"includes_host_traffic": who == "firefox",
                               **_diff(snap, self.kernel_before[who])}
        out = {"kernel": kernel, "connections": connections}
        if self.errors:
            out["errors"] = self.errors
        return out


# --- summaries (console and report) -------------------------------------------------------------------------------


def direction_loss(loss: dict, direction: str) -> dict | None:
    """The share of packets lost in `direction` ("upload" or "download") along
    the whole path, from the senders' transport counters:

        {"lost": 0.0012, "spurious": 0.0004,   # shares of the packets sent
         "segments": [{"hops", "sent", "lost", "spurious"}, ...]}

    The path is covered by the connections spanning the most hops first:
    MASQUE's inner connection runs end to end, so it sees all of the loss and
    its outer one is left out. TCP ends at the proxy, so over CONNECT each hop
    has its own sender, and the hops' shares are combined (a packet makes it
    if it makes it through each hop). None if no connection carried data that
    way."""
    groups: dict[tuple[str, ...], dict] = {}
    for c in loss.get("connections", []):
        if c["direction"] != direction or not c.get("packets_sent") or not c["hops"]:
            continue
        g = groups.setdefault(tuple(c["hops"]), {"hops": list(c["hops"]), "sent": 0,
                                                  "lost": 0, "spurious": 0})
        g["sent"] += c["packets_sent"]
        g["lost"] += c.get("packets_lost") or 0
        g["spurious"] += c.get("packets_spurious") or 0
    if not groups:
        return None
    segments, covered = [], set()
    for hops, g in sorted(groups.items(), key=lambda kv: -len(kv[0])):
        if covered.isdisjoint(hops):
            segments.append(g)
            covered.update(hops)

    def combined(key: str) -> float:
        through = 1.0
        for g in segments:
            through *= 1 - g[key] / g["sent"]
        return 1 - through

    return {"lost": combined("lost"), "spurious": combined("spurious"),
            "segments": sorted(segments, key=lambda g: g["hops"])}


# Kernel counters that indicate a drop or a retransmission, by section.
# TCPDSACKRecv is there to tell how many of the retransmissions were spurious.
KERNEL_EVENTS = {"Udp": ["RcvbufErrors", "SndbufErrors"], "Tcp": ["RetransSegs"],
                 "TcpExt": ["TCPDSACKRecv"]}
LINK_EVENTS = ["rx_dropped", "tx_dropped", "netem_dropped"]


def kernel_events(loss: dict) -> dict[str, int]:
    """The non-zero drop and retransmission counters of a run, e.g.
    {"firefox RcvbufErrors": 128, "proxy pb-px-fx tx_dropped": 3}."""
    out = {}
    for who, k in loss.get("kernel", {}).items():
        for section, names in KERNEL_EVENTS.items():
            for name in names:
                if (k["counters"].get(section) or {}).get(name):
                    out[f"{who} {name}"] = k["counters"][section][name]
        for iface, link in k["links"].items():
            for name in LINK_EVENTS:
                if link.get(name):
                    out[f"{who} {iface} {name}"] = link[name]
    return out


def summarize(loss: dict | None) -> str:
    """A one-line console summary, e.g. `download 0.112% lost
    (firefox-proxy+proxy-server 1914/1703545); kernel: firefox RcvbufErrors
    239`."""
    if not loss:
        return "no loss data"
    parts = []
    for direction in ("upload", "download"):
        dl = direction_loss(loss, direction)
        if dl:
            segs = ", ".join(f"{'+'.join(g['hops'])} {g['lost']}/{g['sent']}"
                             + (f" ({g['spurious']} spurious)" if g["spurious"] else "")
                             for g in dl["segments"])
            parts.append(f"{direction} {100 * dl['lost']:.3g}% lost ({segs})")
    events = kernel_events(loss)
    parts.append("kernel: " + (", ".join(f"{k} {v}" for k, v in events.items())
                               or "no drops or retransmissions"))
    if loss.get("errors"):
        parts.append(f"{len(loss['errors'])} measurement error(s): " + "; ".join(loss["errors"]))
    return "; ".join(parts)
