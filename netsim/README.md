# netsim

A simulated network for the benchmark. The speed test server and the proxy each run in their own network namespace, while Firefox runs in the root namespace. Virtual links with configurable delays establish a network path between them:

```
          firefox-proxy               proxy-server
Firefox ──────────────── connect-proxy ───────────── speedtest-server
198.18.1.1               198.18.1.2                  198.18.2.2
   │                                                     │
   └────────────────────── firefox-server ───────────────┘
```

Direct runs take the `firefox-server` link. Proxied runs take `firefox-proxy`, then `proxy-server`.

## Usage

```sh
netsim/netsim.py list               # the scenarios in scenarios/
netsim/netsim.py apply none         # create the topology if needed, then set the scenario's delays
netsim/netsim.py apply realistic    # switch scenarios; programs that are running keep running
netsim/netsim.py status             # the active scenario and the delay on each link end (all ends with sudo)
netsim/netsim.py down               # remove the namespaces, links and addresses
```

Note that namespaces don't survive across reboots.

## Scenarios

A scenario is a JSON file in [`scenarios/`](scenarios) that specifies each link's properties:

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

The delay applies in each direction, so a link's RTT is twice its delay.

## Details

- The links are veth pairs with a 1500-byte MTU. Each end has a netem qdisc with the link's delay, so each direction is
  delayed once. netem's packet limit is raised to 100000 so that it doesn't drop packets at high throughput.
- In the proxy and server namespaces, the TCP buffer limits are raised to 64 MB (`net.ipv4.tcp_rmem`/`tcp_wmem`). With the host's default 4 MB send buffer, a TCP sender tops out at about 1 Gbit/s at 20 ms RTT. Firefox's side keeps the host's settings.
- Each namespace's address is on its loopback interface, and every peer has a /32 route over its link, with the
  namespace's address as the source.
- The proxy's namespace has no DNS, so it can only reach destinations given as IP addresses, or names in `/etc/hosts`.
