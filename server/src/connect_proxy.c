/*
 * connect-proxy: a libh2o-based HTTPS forward proxy that only supports tunnels:
 *
 *   - HTTP CONNECT (RFC 9110) over HTTP/1.1, HTTP/2 and HTTP/3, for TCP
 *   - CONNECT-UDP (RFC 9298, path /.well-known/masque/udp/{host}/{port}/) over HTTP/3, with UDP payloads carried in HTTP
 *     Datagrams (RFC 9297). The capsule fallback (DATAGRAM capsules on the request stream, the only option over HTTP/1.1 and
 *     HTTP/2) is deliberately not supported: such requests are refused with 400
 *
 * Destinations are restricted by an allowlist (h2o's CONNECT ACL, matched against resolved addresses). The moment a tunnel is
 * established, a log line is printed with the HTTP version, the tunnel type and (for UDP) whether HTTP Datagrams or capsules are
 * used. When the tunnel closes, h2o's access log line is printed (with capsule / stream byte counts), followed by a
 * "tunnel-closed" line (with HTTP Datagram counts, if any).
 */
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "h2o.h"
#include "h2o/http3_server.h"
#include "common.h"

#define MAX_ACL_ENTRIES 64

enum tunnel_type { TUNNEL_TCP, TUNNEL_UDP };

/**
 * Per-request state for tunnel requests. It is a pass-through output stream inserted at the top of the request's ostream chain:
 * h2o does not run response filters for successful tunnels, but it does route every h2o_send through `_ostr_top`, so this is how
 * we observe the moment the 2xx response is submitted (= tunnel established) without patching h2o.
 */
struct tunnel_ostream_t {
    h2o_ostream_t super;
    h2o_req_t *req;
    enum tunnel_type type;
    int established;
    const char *udp_mode; /* "datagrams", or "undecided" if the peer's SETTINGS are pending (h2o decides once they arrive) */
    char *desc;           /* description of the tunnel, built at establishment (the connection may be gone at close) */
    struct timeval established_at;
    /* HTTP Datagram counters (HTTP/3 CONNECT-UDP only); capsule bytes show up in the access log as req_body / resp_body */
    struct {
        uint64_t packets, bytes;
    } datagrams_in, datagrams_out;
    void (*orig_datagram_write)(h2o_req_t *req, h2o_iovec_t *datagrams, size_t num_datagrams);
    void (*orig_datagram_read)(h2o_req_t *req, h2o_iovec_t *datagrams, size_t num_datagrams);
};

static void tunnel_do_send(h2o_ostream_t *_self, h2o_req_t *req, h2o_sendvec_t *bufs, size_t bufcnt, h2o_send_state_t state);

static struct tunnel_ostream_t *find_tunnel_ostream(h2o_req_t *req)
{
    for (h2o_ostream_t *o = req->_ostr_top; o != NULL; o = o->next)
        if (o->do_send == tunnel_do_send)
            return (struct tunnel_ostream_t *)o;
    return NULL;
}

static void count_datagram_read(h2o_req_t *req, h2o_iovec_t *datagrams, size_t num_datagrams);

/* client -> proxy HTTP Datagrams (called by the HTTP/3 layer; forwards to the CONNECT handler) */
static void count_datagram_write(h2o_req_t *req, h2o_iovec_t *datagrams, size_t num_datagrams)
{
    struct tunnel_ostream_t *self = find_tunnel_ostream(req);
    assert(self != NULL);
    /* If the mode was undecided at establishment (the request arrived before the peer's SETTINGS), h2o has decided by now: it only
     * delivers datagrams once the response has been sent, which in that case happens after the SETTINGS arrived. */
    if (self->orig_datagram_read == NULL && req->forward_datagram.read_ != NULL) {
        self->udp_mode = "datagrams";
        self->orig_datagram_read = req->forward_datagram.read_;
        req->forward_datagram.read_ = count_datagram_read;
        bench_log("tunnel-udp-payload %s udp_payload=datagrams (decided after the peer's SETTINGS arrived)", self->desc);
    }
    self->datagrams_in.packets += num_datagrams;
    for (size_t i = 0; i != num_datagrams; ++i)
        self->datagrams_in.bytes += datagrams[i].len;
    self->orig_datagram_write(req, datagrams, num_datagrams);
}

/* proxy -> client HTTP Datagrams (called by the CONNECT handler; forwards to the HTTP/3 layer) */
static void count_datagram_read(h2o_req_t *req, h2o_iovec_t *datagrams, size_t num_datagrams)
{
    struct tunnel_ostream_t *self = find_tunnel_ostream(req);
    assert(self != NULL);
    self->datagrams_out.packets += num_datagrams;
    for (size_t i = 0; i != num_datagrams; ++i)
        self->datagrams_out.bytes += datagrams[i].len;
    self->orig_datagram_read(req, datagrams, num_datagrams);
}

static void describe_request(h2o_req_t *req, enum tunnel_type type, char *buf, size_t bufsz)
{
    char peer[128];
    bench_peer_addr(req->conn, peer, sizeof(peer));
    if (type == TUNNEL_TCP) {
        snprintf(buf, bufsz, "conn=%" PRIu64 " client=%s %s CONNECT target=%.*s", req->conn->id, peer,
                 bench_http_version(req->version), (int)req->authority.len, req->authority.base);
    } else {
        snprintf(buf, bufsz, "conn=%" PRIu64 " client=%s %s CONNECT-UDP target=%.*s", req->conn->id, peer,
                 bench_http_version(req->version), (int)req->path.len, req->path.base);
    }
}

static h2o_iovec_t find_response_header(h2o_req_t *req, const char *name)
{
    for (size_t i = 0; i != req->res.headers.size; ++i) {
        h2o_header_t *h = req->res.headers.entries + i;
        if (h2o_lcstris(h->name->base, h->name->len, name, strlen(name)))
            return h->value;
    }
    return h2o_iovec_init(NULL, 0);
}

static void on_established(struct tunnel_ostream_t *self, h2o_req_t *req)
{
    char *desc = self->desc = h2o_mem_alloc_pool(&req->pool, char, 1024);
    describe_request(req, self->type, desc, 1024);
    h2o_iovec_t proxy_status = find_response_header(req, "proxy-status");
    gettimeofday(&self->established_at, NULL);
    double setup_ms = bench_ms_since(req->timestamps.request_begin_at);

    if (self->type == TUNNEL_TCP) {
        bench_log("tunnel-established %s setup_ms=%.3f proxy_status=\"%.*s\"", desc, setup_ms, (int)proxy_status.len,
                  proxy_status.base);
    } else {
        bench_log("tunnel-established %s udp_payload=%s setup_ms=%.3f proxy_status=\"%.*s\"", desc, self->udp_mode, setup_ms,
                  (int)proxy_status.len, proxy_status.base);
    }
}

static void tunnel_do_send(h2o_ostream_t *_self, h2o_req_t *req, h2o_sendvec_t *bufs, size_t bufcnt, h2o_send_state_t state)
{
    struct tunnel_ostream_t *self = (void *)_self;

    if (self->established || !(req->res.status == 200 || req->res.status == 101)) {
        /* data being forwarded, or an error response (which is logged by the access log) */
        h2o_ostream_send_next(&self->super, req, bufs, bufcnt, state);
        return;
    }

    /* first send of a successful response = the tunnel is being established */
    self->established = 1;
    if (self->type == TUNNEL_UDP) {
        /* Datagrams sent by the client are delivered via `forward_datagram.write_` (set by the CONNECT handler). */
        if (req->forward_datagram.write_ != NULL) {
            self->orig_datagram_write = req->forward_datagram.write_;
            req->forward_datagram.write_ = count_datagram_write;
        }
    }

    int in_progress = h2o_send_state_is_in_progress(state);
    h2o_ostream_send_next(&self->super, req, bufs, bufcnt, state);

    if (self->type == TUNNEL_UDP) {
        /* The HTTP/3 layer installs `forward_datagram.read_` while sending the response headers, iff the peer has advertised
         * SETTINGS_H3_DATAGRAM (and the QUIC connection supports DATAGRAM frames); otherwise the CONNECT handler falls back to
         * DATAGRAM capsules on the stream. That is the decision we log here. */
        if (in_progress && req->forward_datagram.read_ != NULL) {
            self->udp_mode = "datagrams";
            self->orig_datagram_read = req->forward_datagram.read_;
            req->forward_datagram.read_ = count_datagram_read;
        } else {
            /* only when the request arrived before the peer's SETTINGS; if those turn out not to enable HTTP Datagrams, h2o closes
             * the tunnel (capsules are not supported) */
            self->udp_mode = "undecided";
        }
    }
    if (in_progress)
        on_established(self, req);
}

/* Called when the request is disposed of, i.e., after the tunnel has been closed. */
static void on_tunnel_dispose(void *_self)
{
    struct tunnel_ostream_t *self = *(struct tunnel_ostream_t **)_self;
    if (self == NULL || self->desc == NULL)
        return;
    double duration = bench_ms_since(self->established_at) / 1000.0;
    const char *desc = self->desc;
    if (self->type == TUNNEL_UDP && strcmp(self->udp_mode, "datagrams") == 0) {
        bench_log("tunnel-closed %s duration_s=%.3f datagrams_in=%" PRIu64 " (%" PRIu64 " bytes) datagrams_out=%" PRIu64
                  " (%" PRIu64 " bytes)",
                  desc, duration, self->datagrams_in.packets, self->datagrams_in.bytes, self->datagrams_out.packets,
                  self->datagrams_out.bytes);
    } else {
        bench_log("tunnel-closed %s duration_s=%.3f", desc, duration);
    }
}

/**
 * Pre-handler registered in front of h2o's CONNECT / CONNECT-UDP handlers. It never handles the request itself; it only attaches
 * the tunnel ostream. It declares support for request streaming (as the first handler must, otherwise h2o would wait for the end
 * of the request body before dispatching, which never comes for a tunnel) and declines immediately, as h2o requires.
 */
static int on_req_observe(h2o_handler_t *_self, h2o_req_t *req)
{
    enum tunnel_type type;
    if (req->upgrade.base != NULL && h2o_lcstris(req->upgrade.base, req->upgrade.len, H2O_STRLIT("connect-udp"))) {
        type = TUNNEL_UDP;
    } else if (req->upgrade.base == NULL && h2o_memis(req->method.base, req->method.len, H2O_STRLIT("CONNECT"))) {
        type = TUNNEL_TCP;
    } else {
        return -1;
    }

    /* the request may be re-dispatched (e.g., to another pathconf); attach only once */
    if (find_tunnel_ostream(req) != NULL)
        return -1;

    /* UDP payloads are only forwarded as HTTP Datagrams (RFC 9297); the capsule fallback is not supported, so that benchmarks
     * never silently run over it. Over HTTP/1.1 and HTTP/2 there are only capsules; over HTTP/3 the peer must have enabled
     * datagrams. If the peer's SETTINGS have not arrived yet, the request is let through, and h2o tears the tunnel down should it
     * turn out that datagrams cannot be used (see patches/h2o-03-connect-udp-datagrams-only.patch). */
    if (type == TUNNEL_UDP) {
        const char *reason = NULL;
        if (req->version < 0x300) {
            reason = "CONNECT-UDP requires HTTP/3 (HTTP Datagrams); capsules are not supported";
        } else if (h2o_http3_server_peer_supports_datagrams(req->conn) == 0) {
            reason = "the client did not enable HTTP Datagrams (SETTINGS_H3_DATAGRAM); capsules are not supported";
        }
        if (reason != NULL) {
            char desc[1024];
            describe_request(req, type, desc, sizeof(desc));
            bench_log("tunnel-refused %s reason=\"%s\"", desc, reason);
            h2o_send_error_generic(req, 400, "Bad Request", reason, H2O_SEND_ERROR_KEEP_HEADERS);
            return 0;
        }
    }

    struct tunnel_ostream_t *self =
        (void *)h2o_add_ostream(req, H2O_ALIGNOF(struct tunnel_ostream_t), sizeof(struct tunnel_ostream_t), &req->_ostr_top);
    memset((char *)self + sizeof(self->super), 0, sizeof(*self) - sizeof(self->super));
    self->super.do_send = tunnel_do_send;
    self->req = req;
    self->type = type;

    /* get notified when the request is freed */
    struct tunnel_ostream_t **ref = h2o_mem_alloc_shared(&req->pool, sizeof(*ref), on_tunnel_dispose);
    *ref = self;

    return -1;
}

static void register_observer(h2o_pathconf_t *pathconf)
{
    h2o_handler_t *handler = h2o_create_handler(pathconf, sizeof(*handler));
    handler->on_req = on_req_observe;
    handler->supports_request_streaming = 1;
}

static void usage(const char *cmd, const bench_listen_opts_t *opts)
{
    fprintf(stderr, "Usage: %s [options]\n", cmd);
    bench_print_listen_usage(opts);
    fprintf(stderr,
            "  --allow ADDR:PORT    allow tunnels to this destination; may be repeated. ADDR is an IP address (optionally with\n"
            "                       /mask) matched against the resolved destination; PORT may be a range (a-b) or *.\n"
            "                       IPv6 addresses must be bracketed. Default: 127.0.0.1:8443 and [::1]:8443\n"
            "  --no-access-log      do not log requests\n");
    exit(1);
}

int main(int argc, char **argv)
{
    /* CONNECT-UDP carries the origin's QUIC packets in DATAGRAM frames, so ours must be larger than the origin's by the framing
     * overhead. At quicly's default of 1280 bytes they aren't: a client whose Initial packets are below 1280 bytes (Firefox's
     * are) never receives a 1280-byte packet from a quicly origin, as quicly silently drops DATAGRAM payloads that don't fit.
     * A client's PMTUD doesn't help, as it only sizes the client's packets. 1452 fits a 1500-byte MTU over IPv6 as well as IPv4,
     * and is the most quic-go accepts (larger packets don't reach it at all). */
    bench_listen_opts_t opts = {
        .name = "connect-proxy", .default_port = 4433, .cpu = -1, .enable_h3 = 1, .initial_udp_payload = 1452};
    const char *allow[MAX_ACL_ENTRIES];
    size_t num_allow = 0;
    int access_log = 1;

    bench_set_log_name(opts.name);
    for (int i = 1; i < argc; ++i) {
        if (bench_parse_listen_opt(&opts, argc, argv, &i))
            continue;
        if (strcmp(argv[i], "--allow") == 0 && i + 1 < argc) {
            if (num_allow == MAX_ACL_ENTRIES - 1) {
                fprintf(stderr, "too many --allow entries\n");
                exit(1);
            }
            allow[num_allow++] = argv[++i];
        } else if (strcmp(argv[i], "--no-access-log") == 0) {
            access_log = 0;
        } else {
            usage(argv[0], &opts);
        }
    }
    if (num_allow == 0) {
        allow[num_allow++] = "127.0.0.1:8443";
        allow[num_allow++] = "[::1]:8443";
    }

    /* build the ACL: allow the listed destinations, deny everything else (h2o's default is deny as well) */
    h2o_connect_acl_entry_t acl[MAX_ACL_ENTRIES];
    for (size_t i = 0; i != num_allow; ++i) {
        char buf[256];
        snprintf(buf, sizeof(buf), "+%s", allow[i][0] == '+' ? allow[i] + 1 : allow[i]);
        const char *err;
        if ((err = h2o_connect_parse_acl(acl + i, buf)) != NULL) {
            fprintf(stderr, "invalid --allow entry %s: %s\n", allow[i], err);
            exit(1);
        }
    }
    h2o_connect_parse_acl(acl + num_allow, "-*");

    bench_setup_signals();
    bench_pin_cpu(opts.name, opts.cpu);
    for (size_t i = 0; i != num_allow; ++i)
        bench_log("allowing destination %s", allow[i]);

    h2o_globalconf_t config;
    h2o_config_init(&config);
    config.server_name = h2o_iovec_init(H2O_STRLIT("connect-proxy (h2o)"));
    config.max_request_entity_size = SIZE_MAX;
    h2o_hostconf_t *hostconf = h2o_config_register_host(&config, h2o_iovec_init(H2O_STRLIT("default")), 65535);

    h2o_proxy_config_vars_t proxy_config = {
        .io_timeout = H2O_DEFAULT_PROXY_IO_TIMEOUT,
        .connect_timeout = H2O_DEFAULT_PROXY_IO_TIMEOUT,
        .first_byte_timeout = H2O_DEFAULT_PROXY_IO_TIMEOUT,
        .happy_eyeballs = {.name_resolution_delay = H2O_DEFAULT_HAPPY_EYEBALLS_NAME_RESOLUTION_DELAY,
                           .connection_attempt_delay = H2O_DEFAULT_HAPPY_EYEBALLS_CONNECTION_ATTEMPT_DELAY},
        .connect_proxy_status_enabled = 1, /* adds `proxy-status: ...; next-hop=ADDR` to responses (RFC 9209) */
        .max_buffer_size = SIZE_MAX,
    };

    /* request log: emitted when the request completes, i.e. when the tunnel closes (or after an error response) */
    const char *log_fmt = access_log ? "request %H %h \"%m %V %U%q\" status=%s req_body=%{request-body-bytes}x resp_body=%b "
                                       "duration=%{duration}x error=\"%{error}x\""
                                     : NULL;

    /* classic CONNECT (TCP) */
    h2o_pathconf_t *pathconf = h2o_config_register_path(hostconf, "/", 0);
    register_observer(pathconf);
    h2o_connect_register(pathconf, &proxy_config, acl, num_allow + 1);
    if (log_fmt != NULL)
        bench_register_request_logger(pathconf, log_fmt);

    /* CONNECT-UDP (RFC 9298) */
    pathconf = h2o_config_register_path(hostconf, "/.well-known/masque/udp", 0);
    register_observer(pathconf);
    h2o_connect_udp_register(pathconf, &proxy_config, acl, num_allow + 1);
    if (log_fmt != NULL)
        bench_register_request_logger(pathconf, log_fmt);

    h2o_context_t ctx;
    h2o_context_init(&ctx, h2o_evloop_create(), &config);
    bench_start_listeners(&ctx, &config, &opts);

    /* h2o_evloop_run returns non-zero when interrupted (e.g. EINTR from a debugger, profiler or SIGSTOP/SIGCONT); keep going,
     * like h2o's standalone server does. Termination is handled by the signal handlers in bench_setup_signals. */
    for (;;)
        h2o_evloop_run(ctx.loop, INT32_MAX);
    return 0;
}
