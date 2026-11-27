// Runs the real @cloudflare/speedtest client (server/www/speedtest.js, from npm) under Node against the speed test server.
//
//   node tests/node-speedtest/run.mjs [ORIGIN]          (default ORIGIN: https://localhost:8443)
//
// Trust the self-signed certificate(s) with NODE_EXTRA_CA_CERTS. To go through the CONNECT proxy, set PROXY=https://localhost:4433
// (requires `npm install` in this directory, for undici's ProxyAgent: each origin connection is then tunneled with an HTTP/1.1
// CONNECT over TLS to the proxy). QUICK=1 runs an abridged measurement sequence. HTTP1=1 disables HTTP/2 (Node's fetch otherwise
// negotiates it with the origin when connecting directly).
//
// Known Node limitation: with HTTP/2, Node's client resets new streams with ENHANCE_YOUR_CALM while a large upload (>= 25 MB) is
// queued on the same session, which breaks the loaded-latency probes of the full sequence. The server sees no errors (curl
// multiplexing the same pattern works fine); use HTTP1=1 or QUICK=1 for HTTP/2.
const origin = process.argv[2] ?? "https://localhost:8443";
// the client logs every measurement with console.log; keep that for VERBOSE=1 only
const print = console.log.bind(console);
if (!process.env.VERBOSE) console.log = () => {};
globalThis.window = { location: { origin } }; // the client resolves API URLs against window.location.origin
// Node's fetch does not fill in PerformanceResourceTiming.nextHopProtocol (browsers do); the client calls .match() on it. An
// empty string is what browsers report when the protocol is unknown, and makes the client skip its optional calibration step.
{
  const proto = PerformanceResourceTiming.prototype;
  const orig = Object.getOwnPropertyDescriptor(proto, "nextHopProtocol");
  Object.defineProperty(proto, "nextHopProtocol", {
    get() {
      return orig?.get?.call(this) ?? "";
    },
    configurable: true,
  });
}

if (process.env.PROXY) {
  const { ProxyAgent, setGlobalDispatcher } = await import("undici");
  setGlobalDispatcher(new ProxyAgent({ uri: process.env.PROXY }));
  print(`using CONNECT proxy ${process.env.PROXY} (HTTP/1.1 to the origin)`);
} else if (process.env.HTTP1) {
  const { Agent, setGlobalDispatcher } = await import("undici");
  setGlobalDispatcher(new Agent({ allowH2: false }));
  print("using HTTP/1.1");
}

// log the underlying cause of fetch failures (the client only reports "fetch failed")
{
  const origFetch = globalThis.fetch;
  globalThis.fetch = (...args) =>
    origFetch(...args).catch((e) => {
      // requests the client aborts on purpose (e.g. pausing the latency probes) are not failures
      if (!args[1]?.signal?.aborted) console.error(`fetch ${args[0]} failed: ${e}; cause: ${e?.cause?.stack ?? e?.cause}`);
      throw e;
    });
}

const { default: SpeedTest } = await import(new URL("../../server/www/speedtest.js", import.meta.url));

const quickMeasurements = [
  { type: "latency", numPackets: 5 },
  { type: "download", bytes: 1e5, count: 3, bypassMinDuration: true },
  { type: "upload", bytes: 1e5, count: 3, bypassMinDuration: true },
  { type: "download", bytes: 1e7, count: 2, bypassMinDuration: true },
  { type: "upload", bytes: 1e7, count: 2, bypassMinDuration: true },
];

const started = Date.now();
const test = new SpeedTest({
  autoStart: false,
  downloadApiUrl: `${origin}/__down`,
  uploadApiUrl: `${origin}/__up`,
  logAimApiUrl: `${origin}/__results`,
  ...(process.env.QUICK ? { measurements: quickMeasurements } : {}),
});

let errors = 0;
test.onError = (e) => {
  errors++;
  console.error(`speedtest error: ${e}`);
};
if (process.env.VERBOSE)
  test.onResultsChange = ({ type }) => process.stderr.write(`[${((Date.now() - started) / 1000).toFixed(1)}s] ${type} updated\n`);
const loggedResults = new Promise((resolve) => (test.onResultsLogged = resolve));
test.onFinish = async (results) => {
  const s = results.getSummary();
  const mbps = (bps) => (bps === undefined ? "n/a" : `${(bps / 1e6).toFixed(1)} Mbit/s`);
  print(`finished in ${((Date.now() - started) / 1000).toFixed(1)}s`);
  print(`  download:        ${mbps(s.download)}`);
  print(`  upload:          ${mbps(s.upload)}`);
  print(`  latency:         ${s.latency?.toFixed(2)} ms (jitter ${s.jitter?.toFixed(2)} ms)`);
  print(`  loaded latency:  down ${s.downLoadedLatency?.toFixed(2)} ms, up ${s.upLoadedLatency?.toFixed(2)} ms`);
  const logged = await Promise.race([loggedResults, new Promise((r) => setTimeout(() => r("timeout"), 5000))]);
  print(`  results POSTed to /__results: ${JSON.stringify(logged)}`);
  const ok = errors === 0 && s.download > 0 && s.upload > 0 && s.latency > 0;
  print(ok ? "OK" : "FAILED");
  process.exit(ok ? 0 : 1);
};
test.play();
