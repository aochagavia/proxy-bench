"""Fireflare: Firefox runs @cloudflare/speedtest against a self-hosted speed
test server and proxy (../server), and we save its structured results as
JSON.
"""

from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from facts import expected_facts, run_facts, short_name

ROOT = Path(__file__).parent
CACHE = ROOT / ".cache"
# Each run (one invocation) gets its own results/<utc-timestamp>/ unless
# --results-dir says otherwise. results/ itself is not checked in.
RESULTS_ROOT = ROOT / "results"
RESULTS = RESULTS_ROOT
TS_FORMAT = "%Y%m%dT%H%M%SZ"
PROFILE = ROOT / "profile"


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime(TS_FORMAT)


FIREFOX_NIGHTLY_URL = (
    "https://download.mozilla.org/?product=firefox-nightly-latest-ssl"
    "&os=linux64&lang=en-US"
)
# Build of the try push for IP-protection HTTP/3 experiments. Used by
# `--custom-firefox`. Try push:
# https://treeherder.mozilla.org/jobs?repo=try&revision=f8f5d6e9bc1135022c1a4045b27569d089e0d6f9
#
# Patch stack on top of mozilla-central, newest first:
#   f6b3ab99ce  Bug 1978893, hold the refused connect-udp datagram instead of
#               dropping it
#   4d0dd73362  Bug 1978893, stop pacing the inner connect-udp connection
#   37454fe621  Bug 1978893, tell the connect-udp profiler markers apart, and
#               say why output stopped (session id + inner/outer/direct kind)
#   b4aacbc8a3  Bug 1978893, resume the stalled connect-udp inner connection
#               without the backstop timer (ResumeSend, not ForceSend)
#   09fbe1d6c9  Bug 1978893, deliver inbound connect-udp datagrams in one
#               batch per event drain
#   af5f935e5d  Bug 1978893, vendor neqo from upstream now that the
#               backpressure work landed there
#   52f13814be  Widen connect-udp profiler instrumentation to the socket and
#               drive layers
#   180844e31b  Instrument the connect-udp datagram path with profiler markers
#               (queue depth, stall/resume timing per datagram)
#   6d5c9610c2  Proxy remote subresources of loopback-hosted pages via IP
#               Protection
#   a81c291851  Use MASQUE (connect-udp) for the outer connection to the VPN
#               server
#   6a04a5d2a5  Bug 2005211, skip Alt-Svc route validation for the h3 outer
#               VPN connection, which is what carries HTTP/3 to the origin
#   1365cea171  Bug 1978893, back-pressure the inner connect-udp connection
#               instead of queuing datagrams without bound
#   32a57510f1  Bug 1978893, vendor neqo with outbound QUIC datagram
#               backpressure, adapt the neqo_glue FFI
#
# Changed since the previous pin (MeqgTf8TRtOSYzNfySmdUw, rev ae5955e6dae4):
# f6b3ab99ce is new. The inner connection was losing exactly one datagram per
# stall: SendWithAddress accepted a datagram and returned NS_OK with the queue
# already full, so the inner connection looped once more, and the next datagram
# hit the blocked path, was refused without being consumed, and got dropped by
# the output loop. neqo had already counted it as sent, so every stall cost a
# loss-recovery round and fed the congestion controller a loss that never
# happened on the wire. It is now buffered and replayed on the next drain.
# Note MasqueDatagramRefused therefore now means deferred and replayed, not
# dropped: that marker's meaning changed relative to earlier profiles.
#
# Three stacked changes each plausibly move upload, and only the first has a
# runtime switch: inner pacing off (network.http.http3.masque.inner_pacing
# restores the old behavior when true, defaults to false), ResumeSend replacing
# the 17 ms backstop timer, and the refused-datagram buffering above. The pref
# A/B separates pacing from the other two, which cannot be isolated here.
#
# Also in the build: D304159 (Bug 2043768, "Honor http2/http3 prefs in Happy
# Eyeballs v3"), and IPProtectionServerlist gates the synthesized
# MASQUE-primary entry on network.http.http3.enable, so clearing that pref
# leaves the plain CONNECT entry and forces an HTTP/2 CONNECT hop (matrix
# config 3).
#
# All 28 jobs on the push are green, both builds included. The push builds
# linux opt and debug only, no tests, so the known Alt-Svc xpcshell fallout of
# 6a04a5d2a5 (test_bug1948203.js,
# test_happy_eyeballs_altsvc_h3_only_claim.js) did not run here.
FIREFOX_CUSTOM_URL = (
    "https://firefox-ci-tc.services.mozilla.com/api/queue/v1/task/"
    "Oy4_h0JiSl-g4U-jd64ulw/runs/0/artifacts/public/build/target.tar.xz"
)
GECKODRIVER_LATEST_API = (
    "https://api.github.com/repos/mozilla/geckodriver/releases/latest"
)

SPEEDTEST_HTML = (ROOT / "pages" / "speedtest.html").read_bytes()


@dataclass(frozen=True)
class Bench:
    """A self-hosted speed test server + proxy (see ../server) standing in
    for speed.cloudflare.com and the IP-protection (Fastly) proxy.

    IP protection never proxies a loopback destination, nor any subresource of
    a page whose host is loopback (`localhost`, `*.localhost`, 127/8, ::1; see
    IPPProxyableRuleProvider). `localhost4` is in the stock /etc/hosts, resolves
    to 127.0.0.1, and is not on that list, so both the speed test server and
    the page use it. The page is therefore reached through the proxy too, and
    the proxy's allowlist must include the page port.
    """
    server: str   # host:port of the speed test server (HTTPS, h2/h3)
    proxy: str    # host:port of the CONNECT / CONNECT-UDP proxy
    page_port: int

    @property
    def api(self) -> str:
        return f"https://{self.server}"

    @property
    def page_host(self) -> str:
        return self.server.rsplit(":", 1)[0]

    def serverlist(self, *, h3: bool) -> str:
        """IP protection server list (Remote Settings schema) holding just our
        proxy, for browser.ipProtection.override.serverlist. The first protocol
        is the primary proxyInfo and the rest are its failover chain. MASQUE
        (HTTP/3: CONNECT for TCP, connect-udp for QUIC) is offered only when
        HTTP/3 is enabled, otherwise the hop is a plain HTTP/2 CONNECT."""
        host, port = self.proxy.rsplit(":", 1)
        port = int(port)
        protocols = [{"name": "connect", "host": host, "port": port,
                      "scheme": "https"}]
        if h3:
            protocols.insert(0, {
                "name": "masque", "host": host, "port": port,
                "templateString":
                    "/.well-known/masque/udp/{target_host}/{target_port}/",
            })
        return json.dumps([{
            "name": "proxy-bench", "code": "REC",
            "cities": [{"name": "local", "code": "local", "servers": [
                {"hostname": host, "port": port, "protocols": protocols},
            ]}],
        }])


def http_version_short(v: str | None) -> str:
    """Map a verbose HTTP version label ('HTTP/3', 'http/1.1', 'HTTP <= 1.1',
    …) to the compact tag form used in result filenames ('h3', 'h2', 'h1').
    Returns '?' for unknown / missing values."""
    if not v:
        return "?"
    if "3" in v:
        return "h3"
    if "2" in v:
        return "h2"
    if "1" in v:
        return "h1"
    return "?"


def shown(path: Path) -> str:
    """`path` relative to the repo when inside it, for console messages."""
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def require_linux_x86_64() -> None:
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        sys.exit(f"fireflare currently only supports Linux x86_64 "
                 f"(got {platform.system()} {platform.machine()})")


def download(url: str, dest: Path) -> None:
    print(f"  downloading {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)


def ensure_firefox(url: str = FIREFOX_NIGHTLY_URL) -> Path:
    """Download a Firefox build if not cached. Return path to the binary.

    Default downloads the current Linux x86_64 Nightly. Pass a different URL
    (e.g. a Taskcluster try-build artifact) to use a custom build; the cache
    key is derived from the URL so swapping between builds doesn't redownload.
    """
    if url == FIREFOX_NIGHTLY_URL:
        install_dir = CACHE / "firefox"
        label = "Firefox Nightly"
    else:
        key = hashlib.sha1(url.encode()).hexdigest()[:12]
        install_dir = CACHE / f"firefox-{key}"
        label = f"Firefox build ({url})"
    binary = install_dir / "firefox"
    if binary.exists():
        return binary

    print(f"Fetching {label}...")
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req) as resp:
        final_url = resp.url
    suffix = ".tar.xz" if final_url.endswith(".tar.xz") else ".tar.bz2"
    archive = CACHE / f"{install_dir.name}{suffix}"
    download(final_url, archive)

    print(f"  extracting to {install_dir}")
    if install_dir.exists():
        shutil.rmtree(install_dir)
    CACHE.mkdir(parents=True, exist_ok=True)
    # The tarball contains a top-level `firefox/` dir. Extract into a staging
    # dir so we can install into an install_dir whose name doesn't match.
    staging = CACHE / f".staging-{install_dir.name}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()
    with tarfile.open(archive) as tf:
        tf.extractall(staging)
    (staging / "firefox").rename(install_dir)
    shutil.rmtree(staging)
    archive.unlink()

    if not binary.exists():
        sys.exit(f"expected {binary} after extracting Firefox build")
    return binary


def ensure_geckodriver() -> Path:
    """Download the latest geckodriver release if not cached."""
    binary = CACHE / "geckodriver"
    if binary.exists():
        return binary

    print("Fetching latest geckodriver release metadata...")
    with urllib.request.urlopen(GECKODRIVER_LATEST_API) as resp:
        release = json.load(resp)
    asset = next(
        (a for a in release["assets"] if a["name"].endswith("linux64.tar.gz")),
        None,
    )
    if asset is None:
        sys.exit("could not find a linux64 geckodriver asset in latest release")

    archive = CACHE / asset["name"]
    download(asset["browser_download_url"], archive)
    with tarfile.open(archive) as tf:
        tf.extractall(CACHE)
    archive.unlink()

    binary.chmod(0o755)
    return binary


def firefox_version(firefox: Path) -> str:
    out = subprocess.run(
        [str(firefox), "--version"], capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


def firefox_build(firefox: Path) -> dict:
    """Which build `firefox` is, from the application.ini next to it: version,
    BuildID, and for automation builds the source repo and changeset. Saved in
    each result so compare.py can say what each side ran. A local build has no
    SourceStamp, but its BuildID changes on every rebuild."""
    ini = configparser.ConfigParser(interpolation=None)
    ini.read(firefox.parent / "application.ini")
    app = ini["App"] if ini.has_section("App") else {}
    build = {"version": app.get("Version"), "buildId": app.get("BuildID"),
             "sourceRepository": app.get("SourceRepository"),
             "sourceStamp": app.get("SourceStamp")}
    return {k: v for k, v in build.items() if v}


def scrub_profile_test_stubs() -> None:
    """Remove test-stub prefs from the profile before Firefox launches.

    Past sessions can leave `{server}` / `%(server)s` placeholders in
    prefs.js (FxA auth.uri, telemetry, addons blocklist, …). Firefox caches
    these at startup, so clearing at runtime is too late, FxA keeps
    POSTing to `https://{server}/dummy/fxa/oauth/token`. We rewrite
    prefs.js up front so the cached values are sane from the start.
    """
    prefs = PROFILE / "prefs.js"
    if not prefs.exists():
        return
    original = prefs.read_text().splitlines(keepends=True)
    kept = [
        line for line in original
        if "{server}" not in line and "%(server)s" not in line
    ]
    if len(kept) != len(original):
        prefs.write_text("".join(kept))
        print(f"Scrubbed {len(original) - len(kept)} stub pref(s) from prefs.js")


def build_driver(firefox: Path, geckodriver: Path,
                 extra_prefs: dict | None = None,
                 headless: bool = False) -> webdriver.Firefox:
    options = Options()
    options.binary_location = str(firefox)
    # Headed by default so progress is visible during local development;
    # `--headless` for machines without a display (e.g. a server over SSH).
    if headless:
        options.add_argument("-headless")
    # Persist the Firefox profile under ./profile/ so state (prefs, caches,
    # any MASQUE config) carries across runs instead of being wiped with the
    # default throwaway profile.
    options.add_argument("-profile")
    options.add_argument(str(PROFILE))
    # The same profile is used with the latest Nightly and with the (older)
    # custom build, and Firefox otherwise refuses to open a profile last used
    # by a newer version (it exits right away).
    options.add_argument("-allow-downgrade")
    # Disable Firefox's runtime-applied "recommended" WebDriver preferences.
    # Those stub real endpoints (e.g. identity.fxaccounts.auth.uri →
    # https://{server}/dummy/fxa) to isolate tests, which breaks anything
    # that actually needs to talk to Mozilla services, including IP
    # protection. See remote/shared/RecommendedPreferences.sys.mjs.
    options.set_preference("remote.prefs.recommended", False)
    # The page is served from a non-loopback name, so it needs no inclusions,
    # and must not have any.
    options.set_preference("browser.ipProtection.inclusion.match_patterns", "[]")
    # The server and proxy certificates are self-signed (and name `localhost`,
    # not `localhost4`). Marionette's insecure-certs mode skips verification
    # browser-wide, for the proxy hop as well as the origin.
    options.accept_insecure_certs = True
    # Firefox refuses HTTP/3 (closes the QUIC connection after the handshake)
    # to a server whose certificate chains to a root that isn't built in, which
    # a self-signed or overridden one counts as.
    options.set_preference(
        "network.http.http3.disable_when_third_party_roots_found", False)
    # IP protection is off by default; whether the proxy runs is decided per
    # run by set_ip_protection().
    options.set_preference("browser.ipProtection.enabled", True)
    # The egress location picks a country from the server list; ours only has
    # the recommended one.
    options.set_preference("browser.ipProtection.egressLocation", "")
    # Caller-supplied prefs applied at launch (e.g. network.http.http3.enable),
    # so they take effect before any connection rather than mid-session.
    for key, value in (extra_prefs or {}).items():
        options.set_preference(key, value)
    # Clear LD_LIBRARY_PATH inherited from the parent shell: Firefox devs
    # often point it at a local ASAN build, which breaks the downloaded
    # Nightly's updater and makes Firefox exit 127 before Marionette comes up.
    service = Service(
        executable_path=str(geckodriver),
        # Allow Marionette's chrome-context switch, needed to flip privileged
        # prefs at runtime (e.g. browser.ipProtection.userEnabled).
        service_args=["--allow-system-access"],
        log_output=str(CACHE / "geckodriver.log"),
        env={**os.environ, "LD_LIBRARY_PATH": ""},
    )
    return webdriver.Firefox(service=service, options=options)


class _PageHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        page = self.server.page
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, *_args):
        pass


def serve_page(bench: Bench,
               html: bytes = SPEEDTEST_HTML) -> tuple[ThreadingHTTPServer, str]:
    """Serve `html` (by default the speed test page) on every path."""
    server = ThreadingHTTPServer(("127.0.0.1", bench.page_port), _PageHandler)
    server.page = html
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://{bench.page_host}:{bench.page_port}/"


def set_ip_protection(driver: webdriver.Firefox, enabled: bool) -> None:
    """Turn the Firefox IP-protection (MASQUE VPN) proxy on or off at runtime.

    Flipping `browser.ipProtection.userEnabled` alone only changes the
    persisted UI toggle, the proxy doesn't actually start. We also call
    IPPProxyManager.start()/stop() the same way the panel UI does.
    No sign-in is needed: the Firefox Account auth provider is replaced by a
    local stub (see installLocalAuthProvider below).
    """
    print(f"{'Starting' if enabled else 'Stopping'} IP protection proxy...")
    driver.set_script_timeout(60)
    with driver.context(driver.CONTEXT_CHROME):
        if enabled:
            result = driver.execute_async_script("""
                const done = arguments[arguments.length - 1];
                Services.prefs.setBoolPref('browser.ipProtection.userEnabled', true);
                const { IPPProxyManager } = ChromeUtils.importESModule(
                  'moz-src:///toolkit/components/ipprotection/IPPProxyManager.sys.mjs'
                );
                const failed = [];
                const observer = {
                  observe(subject) {
                    try {
                      const ch = subject.QueryInterface(Ci.nsIHttpChannel);
                      if (!Components.isSuccessCode(ch.status)) {
                        failed.push({
                          url: ch.URI.spec,
                          status: '0x' + (ch.status >>> 0).toString(16),
                        });
                      }
                    } catch (e) {}
                  },
                };
                Services.obs.addObserver(observer, 'http-on-stop-request');
                // Replace the Firefox Account auth provider with a local stub,
                // so no sign-in (and no request to Mozilla's Guardian service)
                // is needed: it is always "ready" and hands out an unsigned
                // pass. Firefox never checks the pass's signature, and our
                // proxy ignores the pass. Everything in IP protection reaches
                // the provider through IPProtectionService.authProvider, so
                // swapping it at runtime is enough.
                async function installLocalAuthProvider() {
                  const base = 'moz-src:///toolkit/components/ipprotection/';
                  const { IPPAuthProvider } = ChromeUtils.importESModule(
                    base + 'IPPAuthProvider.sys.mjs');
                  const { ProxyPass, ProxyUsage } = ChromeUtils.importESModule(
                    base + 'GuardianTypes.sys.mjs');
                  const { IPProtectionService } = ChromeUtils.importESModule(
                    base + 'IPProtectionService.sys.mjs');
                  if (IPProtectionService.authProvider?.isFireflareStub) return;
                  const now = Math.floor(Date.now() / 1000);
                  const b64 = o => btoa(JSON.stringify(o));
                  const token = [
                    b64({ alg: 'none', typ: 'JWT' }),
                    // all claims are required by ProxyPass.bodySchema
                    b64({ sub: 'fireflare', aud: 'https://localhost/',
                          iss: 'fireflare', iat: now, nbf: now - 60,
                          exp: now + 7 * 24 * 3600 }),
                    'unsigned',
                  ].join('.');
                  const unlimited = () => new ProxyUsage(null, null, null, true);
                  class LocalAuthProvider extends IPPAuthProvider {
                    get isFireflareStub() { return true; }
                    get isReady() { return true; }
                    get hasUpgraded() { return true; }
                    get helpers() { return []; }
                    async enroll() { return { isEnrolledAndEntitled: true }; }
                    async aboutToStart() { return null; }
                    async fetchProxyPass() {
                      return { pass: new ProxyPass(token), status: 200,
                               usage: unlimited() };
                    }
                    async fetchProxyUsage() { return unlimited(); }
                  }
                  IPProtectionService.setAuthProvider(new LocalAuthProvider());
                  IPProtectionService.updateState();
                }
                // The proxy may already be up: IP protection restores its
                // last state at startup. A second start() then re-initializes
                // the live connection and fails ("Double initialization").
                //
                // It can also be up in a narrower mode (inclusion-only, from
                // auto-activation), which would leave our traffic direct, so
                // restart it then. isDefaultModeActive is undefined on older
                // builds, which have no such modes.
                const starting = (async () => {
                  await installLocalAuthProvider();
                  if (IPPProxyManager.state === 'activating') {
                    // Joins the activation already in flight.
                    await IPPProxyManager.start(true, false);
                  }
                  if (IPPProxyManager.state === 'active' &&
                      IPPProxyManager.isDefaultModeActive === false) {
                    await IPPProxyManager.stop();
                  }
                  if (IPPProxyManager.state === 'active') {
                    return { started: true, alreadyActive: true };
                  }
                  return IPPProxyManager.start(true, false);
                })();
                starting.then(
                  r => {
                    Services.obs.removeObserver(observer, 'http-on-stop-request');
                    // Record proxyInfo from the first proxied channel during
                    // the test so collect_proxy_info() knows which host/port
                    // to look up in the HTTP connection table. Stashed on the
                    // IPPProxyManager singleton because Marionette's chrome
                    // sandbox does not share globalThis across execute_script
                    // calls, but this singleton is shared.
                    IPPProxyManager.__fireflare_proxy = null;
                    const proxyObs = {
                      observe(subject) {
                        if (IPPProxyManager.__fireflare_proxy) return;
                        try {
                          const ch = subject.QueryInterface(Ci.nsIHttpChannel);
                          const pi = ch.QueryInterface(Ci.nsIProxiedChannel).proxyInfo;
                          if (!pi || pi.type === 'direct') return;
                          IPPProxyManager.__fireflare_proxy = {
                            type: pi.type, host: pi.host, port: pi.port,
                          };
                        } catch (e) {}
                      },
                    };
                    Services.obs.addObserver(proxyObs, 'http-on-stop-request');
                    IPPProxyManager.__fireflare_obs = proxyObs;
                    // start() reports failure as {started: false, error},
                    // where error is a string code or a thrown Error, which
                    // would serialize as {}.
                    const res = { ...(r || {}) };
                    if (res.error && typeof res.error !== 'string') {
                      res.error = String(res.error) +
                        (res.error.stack ? '\\n' + res.error.stack : '');
                    }
                    done({
                      result: res,
                      failed,
                      state: IPPProxyManager.state,
                      isActive: IPPProxyManager.isActive,
                    });
                  },
                  e => {
                    Services.obs.removeObserver(observer, 'http-on-stop-request');
                    done({
                      result: { error: String(e) },
                      failed,
                      state: IPPProxyManager.state,
                      isActive: IPPProxyManager.isActive,
                    });
                  }
                );
            """)
            if result["result"].get("error"):
                if result["failed"]:
                    print("Failed HTTP channels during VPN start:")
                    for f in result["failed"]:
                        print(f"  {f['status']:>12}  {f['url']}")
                sys.exit(f"VPN start failed: {result['result']['error']}")
            if result.get("state") != "active":
                sys.exit(
                    f"VPN start returned without error but proxy is not "
                    f"active (state={result.get('state')!r}, "
                    f"start() returned {result.get('result')!r})"
                )
        else:
            driver.execute_async_script("""
                const done = arguments[arguments.length - 1];
                Services.prefs.setBoolPref('browser.ipProtection.userEnabled', false);
                const { IPPProxyManager } = ChromeUtils.importESModule(
                  'moz-src:///toolkit/components/ipprotection/IPPProxyManager.sys.mjs'
                );
                IPPProxyManager.stop().then(() => done(null));
            """)


def collect_proxy_info(driver: webdriver.Firefox) -> dict | None:
    """Return the proxyInfo from the first proxied channel plus the actual
    HTTP version negotiated on the connection to the proxy. None if no
    proxied channel was seen (e.g. VPN disabled).

    Firefox creates a wildcard `*:0` entry in its HTTP connection table for
    HTTPS-proxy h2 coalescing (see nsHttpConnectionInfo::CreateWildCard);
    that row's `httpVersion` is the ALPN-negotiated protocol on the
    browser↔proxy connection (HTTP/2 or `HTTP <= 1.1`).
    """
    driver.set_script_timeout(10)
    with driver.context(driver.CONTEXT_CHROME):
        return driver.execute_async_script("""
            const done = arguments[arguments.length - 1];
            const { IPPProxyManager } = ChromeUtils.importESModule(
              'moz-src:///toolkit/components/ipprotection/IPPProxyManager.sys.mjs'
            );
            const info = IPPProxyManager.__fireflare_proxy || null;
            const obs = IPPProxyManager.__fireflare_obs;
            if (obs) {
              try { Services.obs.removeObserver(obs, 'http-on-stop-request'); } catch (e) {}
              IPPProxyManager.__fireflare_obs = null;
            }
            IPPProxyManager.__fireflare_proxy = null;
            if (!info) { done(null); return; }
            const dashboard = Cc['@mozilla.org/network/dashboard;1']
              .getService(Ci.nsIDashboard);
            // This reports only the TRANSPORT to the proxy (Firefox to the
            // proxy server), NOT how the proxy reaches the origin. An h3
            // transport does not imply connect-udp to the origin: Firefox can
            // (and currently does) tunnel the origin via classic CONNECT over
            // an h3 proxy connection, leaving the origin on h2. The origin's
            // own HTTP version (result.trace.http) is the signal for that.
            // - h3 transport: the QUIC connection to the proxy never gets a
            //   wildcard *:0 row (CreateWildCard is HTTPS/h2 only). Detect it
            //   via an active UDP socket on the proxy port; QUIC implies h3.
            // - h2 / h1 transport: the connection manager creates a wildcard
            //   `*:0` row for h2 coalescing; its httpVersion is the ALPN
            //   negotiated with the proxy (HTTP/2 or HTTP <= 1.1).
            // A masque proxyInfo whose QUIC connection failed falls back to
            // its CONNECT entry over TCP, so look for a TCP hop too.
            const tcpHop = () => {
              dashboard.requestHttpConnections(httpData => {
                let httpVersion = null;
                for (const c of httpData.connections) {
                  if (c.host === '*' && c.port === 0) {
                    httpVersion = c.httpVersion;
                    break;
                  }
                }
                done({ ...info, httpVersion });
              });
            };
            if (info.type === 'masque') {
              dashboard.requestSockets(sockData => {
                for (const s of (sockData.sockets || [])) {
                  if (s.port === info.port && s.active && s.type === 'UDP') {
                    done({ ...info, httpVersion: 'HTTP/3' });
                    return;
                  }
                }
                tcpHop();
              });
            } else {
              tcpHop();
            }
        """)


def disable_http_cache(driver: webdriver.Firefox) -> None:
    """Disable the disk+memory HTTP cache so every request is a live network
    response. Without this the persistent profile serves/revalidates responses
    from cache, which skips the live Alt-Svc processing path and pins requests
    to the cached (h2) connection, masking the h3 (connect-udp) inner route.
    """
    with driver.context(driver.CONTEXT_CHROME):
        driver.execute_script("""
            Services.prefs.setBoolPref('browser.cache.disk.enable', false);
            Services.prefs.setBoolPref('browser.cache.memory.enable', false);
        """)


def prime_h3_altsvc(driver: webdriver.Firefox, url: str) -> None:
    """Make the speedtest run over h3 to the origin, directly or through the
    MASQUE proxy.

    The server has no HTTPS RR, so the only h3 signal is Alt-Svc on a
    reconnect (the server must run with --alt-svc). A single page load would
    open one h2 connection (or CONNECT tunnel), learn Alt-Svc, then reuse that
    h2 connection for the whole test. So we first prime: fetch the origin once
    (h2) to store its h3 Alt-Svc mapping, then drop all connections and clear
    the h3-excluded list so the speedtest's own requests open fresh connections
    that take the h3 (connect-udp) route from the now-stored mapping.

    `url` is our test page in its `prime` mode, which makes the fetch itself
    (see speedtest.html), and we wait for it to say it's done.
    """
    print("Priming h3 Alt-Svc for the origin...")
    driver.get(url)
    deadline = time.monotonic() + 30
    while not driver.execute_script("return window.__fireflare_primed || null;"):
        err = driver.execute_script("return window.__fireflare_error || null;")
        if err:
            sys.exit(f"h3 priming failed: {err}")
        if time.monotonic() > deadline:
            sys.exit("h3 priming did not complete within 30s")
        time.sleep(0.2)
    time.sleep(2)
    with driver.context(driver.CONTEXT_CHROME):
        driver.execute_script("""
            Services.obs.notifyObservers(null, 'net:cancel-all-connections');
            Services.obs.notifyObservers(null, 'network:reset-http3-excluded-list');
        """)
    time.sleep(2)


# Firefox Profiler "Networking" preset, from the devtools definition in
# devtools/shared/performance-new/prefs-presets.sys.mjs (networking). The
# upstream preset also lists "java" (Android Java-stack sampling); dropped here
# since it is a no-op on desktop Linux.
PROFILER_ENTRIES = 128 * 1024 * 1024
PROFILER_INTERVAL = 1
PROFILER_FEATURES = ["screenshots", "js", "stackwalk", "cpu", "processcpu",
                     "bandwidth", "memory"]
PROFILER_THREADS = ["Cache2 I/O", "Compositor", "DNS Resolver", "DOM Worker",
                    "GeckoMain", "Renderer", "Socket Thread", "StreamTrans",
                    "SwComposite", "TRR Background"]


def start_profiler(driver: webdriver.Firefox) -> None:
    """Start the Gecko profiler with the Firefox Profiler 'Networking' preset."""
    print("Starting profiler (Networking preset)...")
    with driver.context(driver.CONTEXT_CHROME):
        driver.execute_script(
            "const [entries, interval, features, threads] = arguments;"
            "Services.profiler.StartProfiler(entries, interval, features, threads);",
            PROFILER_ENTRIES, PROFILER_INTERVAL, PROFILER_FEATURES, PROFILER_THREADS,
        )


def capture_profiler(driver: webdriver.Firefox, path: Path) -> None:
    """Dump the collected profile to `path` (load it at profiler.firefox.com),
    then stop the profiler. The target directory must already exist."""
    driver.set_script_timeout(180)
    with driver.context(driver.CONTEXT_CHROME):
        err = driver.execute_async_script(
            "const filename = arguments[0];"
            "const done = arguments[arguments.length - 1];"
            "Services.profiler.dumpProfileToFileAsync(filename).then("
            "  () => { Services.profiler.StopProfiler(); done(null); },"
            "  e => done(String(e)));",
            str(path),
        )
    if err:
        raise RuntimeError(err)


def collect_results(driver: webdriver.Firefox, url: str, timeout_s: int = 300) -> dict:
    driver.get(url)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        err = driver.execute_script("return window.__fireflare_error || null;")
        if err:
            sys.exit(f"speed test error: {err}")
        result = driver.execute_script("return window.__fireflare_result || null;")
        if result is not None:
            return result
        time.sleep(1)
    sys.exit(f"speed test did not complete within {timeout_s}s")


def save_result(result: dict, *, debug: bool, label: str | None = None) -> Path:
    ts = utc_timestamp()
    parts = []
    if label:
        parts.append(label)
    if debug:
        parts.append("debug")
    proxy = result.get("proxy")
    if proxy:
        parts.append(f"proxy-{http_version_short(proxy.get('httpVersion'))}")
    parts.append(f"origin-{http_version_short((result.get('trace') or {}).get('http'))}")
    parts.append(ts)
    out_path = RESULTS / ("-".join(parts) + ".json")
    out_path.write_text(json.dumps(result, indent=2))
    print(f"Saved {shown(out_path)}")
    return out_path


def run_once(firefox: Path, geckodriver: Path, base_url: str, *, vpn: bool,
             h3: bool, debug: bool, disable_h3: bool = False,
             label: str | None = None, profile: bool = False,
             headless: bool = False, bench: Bench,
             extra_prefs: dict | None = None) -> dict:
    """Run a single speed test in its own Firefox session and save the result.
    Returns the result dict (with the negotiated proxy hop + origin protocol,
    so callers can confirm what actually happened at runtime)."""
    # What this run is expected to do, in the same words the report uses for
    # what it turned out to do. A prediction until the result comes back, so
    # both the console and the page say so.
    expected = short_name(expected_facts(vpn=vpn, h3=h3, disable_h3=disable_h3))
    qs = []
    if h3:
        qs.append("h3=1")
    if debug:
        qs.append("debug=1")
    # Surfaced in the page so the browser window says which config is running
    # instead of just "running @cloudflare/speedtest...".
    qs.append(f"desc={urllib.parse.quote(expected)}")
    if label:
        qs.append(f"label={urllib.parse.quote(label)}")
    qs.append(f"api={urllib.parse.quote(bench.api)}")
    url = base_url + "?" + "&".join(qs)
    scrub_profile_test_stubs()
    # Set the h3 pref at launch (before any connection) so the proxy comes up on
    # the intended transport: h2 CONNECT when h3 is disabled, h3/connect-udp when
    # enabled. Set explicitly every run so a value persisted by a prior
    # disable_h3 run can't leak in.
    prefs = {
        "network.http.http3.enable": not disable_h3,
        "browser.ipProtection.override.serverlist":
            bench.serverlist(h3=not disable_h3),
        # The server advertises h3 on the same host the non-h3 configs use
        # (there's no separate h3-only endpoint), and the profile remembers
        # Alt-Svc mappings across runs. So honor Alt-Svc only on runs meant to
        # reach the origin over h3. This doesn't affect the hop to the proxy,
        # which doesn't use Alt-Svc.
        "network.http.altsvc.enabled": h3,
    }
    # Caller-supplied prefs (e.g. probe.py --pref) go last, so they win.
    prefs.update(extra_prefs or {})
    driver = build_driver(firefox, geckodriver, extra_prefs=prefs,
                          headless=headless)
    prof_tmp = None
    try:
        print(f"Expecting: {expected}")
        print(f"Serving {url}")
        # Always flip the VPN toggle to the requested state, the persisted
        # profile may have left it on from a previous run.
        set_ip_protection(driver, vpn)
        if vpn or h3:
            disable_http_cache(driver)
        # For h3 we must prime the origin's Alt-Svc and force fresh
        # connections, otherwise the speedtest reuses the initial h2 one.
        if h3:
            prime_h3_altsvc(driver, url + "&prime=1")
        if profile:
            start_profiler(driver)
        print("Running speed test...")
        result = collect_results(driver, url)
        if vpn:
            result["proxy"] = collect_proxy_info(driver)
        if profile:
            prof_tmp = CACHE / "fireflare-profile.json"
            try:
                capture_profiler(driver, prof_tmp)
            except Exception as e:
                print(f"profiler capture failed: {e}")
                prof_tmp = None
    finally:
        driver.quit()
    if label:
        result["config"] = label
    result["bench"] = {"server": bench.server, "proxy": bench.proxy}
    result["build"] = firefox_build(firefox)
    out_path = save_result(result, debug=debug, label=label)
    if prof_tmp and prof_tmp.exists():
        prof_path = out_path.with_name(out_path.stem + ".profile.json")
        shutil.move(str(prof_tmp), str(prof_path))
        print(f"Saved {shown(prof_path)}")
    return result


# The comparison matrix. All configs run on the custom build (FIREFOX_CUSTOM_URL):
# the proxy transport follows the inner automatically, a TCP inner (normal
# endpoint) tunnels via h3 CONNECT, a QUIC inner (h3 endpoint, primed) via h3
# connect-udp/MASQUE. Protocols are confirmed from each result at runtime.
MATRIX = [
    # label, run_once kwargs, skip_reason
    ("1-direct-h1h2",    dict(vpn=False, h3=False), None),
    ("2-direct-h3",      dict(vpn=False, h3=True),  None),
    ("3-proxy-h2connect", dict(vpn=True, h3=False, disable_h3=True), None),
    ("4-proxy-h3connect", dict(vpn=True, h3=False), None),
    ("5-proxy-h3masque",  dict(vpn=True, h3=True),  None),
]


def run_matrix(firefox: Path, geckodriver: Path, *, debug: bool,
               profile: bool = False, headless: bool = False,
               bench: Bench) -> None:
    server, base_url = serve_page(bench)
    summary = []
    try:
        for i, (label, kwargs, skip_reason) in enumerate(MATRIX, start=1):
            print(f"\n===== matrix {i}/{len(MATRIX)}: "
                  f"{short_name(expected_facts(**kwargs))} ({label}) =====")
            if skip_reason:
                print(f"SKIP {label}: {skip_reason}")
                summary.append((label, "skipped", skip_reason))
                continue
            # run_once -> set_ip_protection/collect_results sys.exit on a failed
            # run; VPN start in particular hits a transient "pass-unavailable"
            # when toggled rapidly. Retry a few times, and never let one config
            # abort the rest of the matrix.
            result = None
            for attempt in range(1, 4):
                try:
                    result = run_once(firefox, geckodriver, base_url, debug=debug,
                                      label=label, profile=profile,
                                      headless=headless, bench=bench, **kwargs)
                    break
                except SystemExit as e:
                    print(f"FAILED {label} (attempt {attempt}/3): {e}")
                    if attempt < 3:
                        time.sleep(10)
            if result is None:
                summary.append((label, "FAILED", "all attempts failed"))
                continue
            down = result.get("downloadBandwidth") or 0
            up = result.get("uploadBandwidth") or 0
            summary.append((label, short_name(run_facts(result)),
                            f"down={down / 1e6:.1f}Mbps up={up / 1e6:.1f}Mbps"))
    finally:
        server.shutdown()
    print("\n===== matrix summary (confirmed at runtime) =====")
    for row in summary:
        print("  " + "  |  ".join(str(c) for c in row))


def add_browser_args(parser: argparse.ArgumentParser) -> None:
    """Options shared by main.py and probe.py: which Firefox and profile to
    run, how, and where the speed test server and proxy are."""
    parser.add_argument(
        "--profile", action="store_true",
        help="capture a Firefox Profiler profile (Networking preset) during "
             "each run, saved next to the result as <name>.profile.json "
             "(load at profiler.firefox.com)",
    )
    parser.add_argument(
        "--headless", action="store_true",
        help="run Firefox without a window (for machines without a display, "
             "e.g. a server over SSH)",
    )
    parser.add_argument(
        "--firefox", type=Path, metavar="PATH",
        help="use this Firefox binary (e.g. a local build's "
             "obj-*/dist/bin/firefox) instead of downloading one",
    )
    parser.add_argument(
        "--profile-dir", type=Path, metavar="DIR", default=PROFILE,
        help="persistent Firefox profile to use (default: ./profile, created "
             "on first run)",
    )
    parser.add_argument(
        "--server", default="localhost4:8443", metavar="HOST:PORT",
        help="speed test server (default: %(default)s). The host "
             "must resolve to the server but not be a loopback name or IP, "
             "which IP protection never proxies",
    )
    parser.add_argument(
        "--proxy", default="localhost:4433", metavar="HOST:PORT",
        help="CONNECT / CONNECT-UDP proxy (default: %(default)s)",
    )
    parser.add_argument(
        "--page-port", type=int, default=8080, metavar="PORT",
        help="port the test page is served on (default: "
             "%(default)s). The page goes through the proxy, so the proxy must "
             "allow 127.0.0.1:PORT",
    )


def bench_from_args(args: argparse.Namespace) -> Bench:
    return Bench(server=args.server, proxy=args.proxy,
                 page_port=args.page_port)


def resolve_firefox(path: Path | None, *, custom: bool) -> Path:
    """`path` if given (it must exist), else a downloaded build: the custom
    one (FIREFOX_CUSTOM_URL) with `custom`, otherwise the latest Nightly."""
    if path:
        firefox = path.resolve()
        if not firefox.is_file():
            sys.exit(f"--firefox {firefox} not found")
        return firefox
    return ensure_firefox(FIREFOX_CUSTOM_URL if custom else FIREFOX_NIGHTLY_URL)


def main() -> None:
    global PROFILE, RESULTS
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--h3", action="store_true",
        help="reach the origin over HTTP/3 (learned via Alt-Svc, which the "
             "run primes first)",
    )
    parser.add_argument(
        "--vpn", action="store_true",
        help="enable Firefox's IP protection, pointed at the local proxy, "
             "before measuring (no sign-in needed, see the README)",
    )
    parser.add_argument(
        "--debug", action="store_true",
        help="run a minimal speed test (1 of each measurement) to make "
             "end-to-end iteration fast; numbers are not meaningful",
    )
    parser.add_argument(
        "--custom-firefox", action="store_true",
        help="use the hardcoded custom build (see FIREFOX_CUSTOM_URL) "
             "instead of the latest Nightly",
    )
    parser.add_argument(
        "--matrix", action="store_true",
        help="run the full comparison matrix (direct h2, direct h3, VPN "
             "h2-CONNECT, VPN h3-CONNECT, VPN h3-MASQUE) on the custom build, "
             "one result per config",
    )
    parser.add_argument(
        "--repeat", type=int, default=1, metavar="N",
        help="run N times (the whole matrix N times with --matrix, so the "
             "configs interleave), one result JSON per run. Use 5 or more for "
             "compare.py to tell real differences from noise",
    )
    parser.add_argument(
        "--results-dir", type=Path, metavar="DIR",
        help="where to save result JSONs (default: a new "
             "./results/<utc-timestamp>/)",
    )
    add_browser_args(parser)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")

    require_linux_x86_64()
    PROFILE = args.profile_dir.resolve()
    RESULTS = (args.results_dir or RESULTS_ROOT / utc_timestamp()).resolve()
    CACHE.mkdir(exist_ok=True)
    RESULTS.mkdir(parents=True, exist_ok=True)
    PROFILE.mkdir(exist_ok=True)

    bench = bench_from_args(args)
    # The matrix always uses the custom build (configs 4/5 need it).
    firefox = resolve_firefox(args.firefox,
                              custom=args.custom_firefox or args.matrix)
    geckodriver = ensure_geckodriver()
    print(f"Using {firefox_version(firefox)}")

    def repeat_header(i: int) -> None:
        if args.repeat > 1:
            print(f"\n########## repeat {i}/{args.repeat} ##########")

    if args.matrix:
        for i in range(1, args.repeat + 1):
            repeat_header(i)
            run_matrix(firefox, geckodriver, debug=args.debug,
                       profile=args.profile, headless=args.headless, bench=bench)
        return

    server, base_url = serve_page(bench)
    try:
        for i in range(1, args.repeat + 1):
            repeat_header(i)
            run_once(firefox, geckodriver, base_url, vpn=args.vpn, h3=args.h3,
                     debug=args.debug, profile=args.profile,
                     headless=args.headless, bench=bench)
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
