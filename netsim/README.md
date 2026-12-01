# netsim

A simulated network for the benchmark. The speed test server and the proxy each run in their own network namespace, and
virtual links with configurable delays join them to Firefox, which stays in the root namespace:

```
          firefox-proxy               proxy-server
Firefox ──────────────── connect-proxy ───────────── speedtest-server
198.18.1.1               198.18.1.2                  198.18.2.2
   │                                                     │
   └────────────────────── firefox-server ───────────────┘
```

Direct runs take the `firefox-server` link. Proxied runs take `firefox-proxy`, then `proxy-server`. The addresses are in
198.18.0.0/15, the range reserved for benchmarking (RFC 2544), because Firefox's IP protection never proxies loopback or
private addresses.

## Usage

```sh
netsim/netsim.py list               # the scenarios in scenarios/
netsim/netsim.py apply none         # create the topology if needed, then set the scenario's delays
netsim/netsim.py apply realistic    # switch scenarios; programs that are running keep running
netsim/netsim.py status             # the active scenario and the delay on each link end (all ends with sudo)
netsim/netsim.py down               # remove the namespaces, links and addresses
```

`apply` and `down` re-run themselves with sudo. Namespaces don't survive a reboot, so run `apply` again after one. Start
the server and proxy after `apply` (`server/scripts/run-all.sh` puts them in their namespaces). If you start them before,
they run in the root namespace without the addresses they need, and fail.

## Scenarios

A scenario is a JSON file in [`scenarios/`](scenarios) that gives every link a one-way delay:

```json
{
  "description": "10 ms to the proxy, 15 ms on to the server, 25 ms direct (one way)",
  "links": {
    "firefox-proxy": {"delay_ms": 10},
    "proxy-server": {"delay_ms": 15},
    "firefox-server": {"delay_ms": 25}
  }
}
```

The delay applies in each direction, so a link's RTT is twice its delay. In `realistic`, that's 20 ms to the proxy,
50 ms (20 + 30) through the proxy to the server, and 50 ms direct. All three links must be given, and unknown keys are
rejected. `apply` also takes a path to a scenario file outside `scenarios/`.

`fireflare` (../firefox) records the active scenario in each result, and refuses to run while the delays on the links
don't match the applied scenario (e.g. after a manual `tc` change).

## Details

- The links are veth pairs with a 1500-byte MTU. Each end has a netem qdisc with the link's delay, so each direction is
  delayed once. Offloads (TSO/GSO/UDP GSO) stay on: netem delays a whole batch at once, like packets sent back to back.
  netem's packet limit is raised to 100000 so that it doesn't drop packets at high throughput. The default of 1000
  overflows at a few Gbit/s with tens of ms of delay.
- In the proxy and server namespaces, the TCP buffer limits are raised to 64 MB (`net.ipv4.tcp_rmem`/`tcp_wmem`, which
  are per namespace). With the host's default 4 MB send buffer, a TCP sender tops out at about 1 Gbit/s at 20 ms RTT.
  Real servers raise it too. Firefox's side keeps the host's settings.
- Each namespace's address is on its loopback interface, and every peer has a /32 route over its link, with the
  namespace's address as the source.
- The active scenario is stored as the alias of the root's end of the `firefox-proxy` link (`pb-fx-px`), so it goes
  away with the topology. Only the root namespace's link ends can be read without root, so `active()` checks those
  against the stored scenario.
- The proxy's namespace has no DNS, so it can only reach destinations given as IP addresses, or names in `/etc/hosts`.
