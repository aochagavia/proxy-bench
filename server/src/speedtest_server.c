/*
 * speedtest-server: a libh2o-based HTTPS server (HTTP/2, HTTP/3) that mimics the endpoints of speed.cloudflare.com used
 * by the @cloudflare/speedtest client:
 *
 *   GET  /__down?bytes=N   responds with N bytes (used for download measurements, and with bytes=0 for latency measurements)
 *   POST /__up?bytes=N     consumes the request body and responds with an empty 200
 *   POST /__results        accepts the final results the client posts (logAimApiUrl), responds with "{}"
 *   OPTIONS *              CORS preflight
 *   GET  /...              static files from --docroot (e.g. a page embedding the speed test client), with CORS
 *
 * All API responses carry the CORS / Timing-Allow-Origin / Server-Timing headers the client relies on.
 */
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include "h2o.h"
#include "common.h"

/* upper bound for ?bytes=, to keep a typo from streaming forever (Cloudflare's own limit is lower) */
#define MAX_DOWNLOAD_BYTES (10ULL * 1000 * 1000 * 1000)
#define DOWNLOAD_CHUNK_SIZE (256 * 1024)

static char download_chunk[DOWNLOAD_CHUNK_SIZE];
static const char *alt_svc_value = NULL;

/* ---------------------------------------------------------------------------------------------------------------------------- */
/* helpers */

static void add_common_headers(h2o_req_t *req)
{
    h2o_mem_pool_t *pool = &req->pool;
    h2o_headers_t *headers = &req->res.headers;
    h2o_add_header_by_str(pool, headers, H2O_STRLIT("access-control-allow-origin"), 0, NULL, H2O_STRLIT("*"));
    h2o_add_header_by_str(pool, headers, H2O_STRLIT("access-control-expose-headers"), 0, NULL,
                          H2O_STRLIT("server-timing, cf-meta-request-time"));
    h2o_add_header_by_str(pool, headers, H2O_STRLIT("timing-allow-origin"), 0, NULL, H2O_STRLIT("*"));
    h2o_add_header(pool, headers, H2O_TOKEN_CACHE_CONTROL, NULL, H2O_STRLIT("no-store, no-cache, no-transform"));
    if (alt_svc_value != NULL)
        h2o_add_header(pool, headers, H2O_TOKEN_ALT_SVC, NULL, alt_svc_value, strlen(alt_svc_value));

    /* Server-Timing: time spent processing the request so far, as Cloudflare does (the client subtracts it from TTFB) */
    double dur_ms = bench_ms_since(req->timestamps.request_begin_at);
    char *buf = h2o_mem_alloc_pool(pool, char, 64);
    int len = snprintf(buf, 64, "cfRequestDuration;dur=%.3f", dur_ms);
    h2o_add_header_by_str(pool, headers, H2O_STRLIT("server-timing"), 0, NULL, buf, len);

    /* the time the request was received, in ms since epoch (only consumed by the client when result logging is enabled) */
    buf = h2o_mem_alloc_pool(pool, char, 32);
    len = snprintf(buf, 32, "%" PRIu64,
                   (uint64_t)req->timestamps.request_begin_at.tv_sec * 1000 + req->timestamps.request_begin_at.tv_usec / 1000);
    h2o_add_header_by_str(pool, headers, H2O_STRLIT("cf-meta-request-time"), 0, NULL, buf, len);
}

/* Extracts the value of `bytes` from the query string. Returns 0 if found and valid, -1 otherwise. */
static int parse_bytes_param(h2o_req_t *req, uint64_t *out)
{
    if (req->query_at == SIZE_MAX)
        return -1;
    const char *p = req->path.base + req->query_at + 1, *end = req->path.base + req->path.len;
    while (p < end) {
        const char *amp = memchr(p, '&', end - p);
        const char *param_end = amp != NULL ? amp : end;
        if (param_end - p > 6 && memcmp(p, "bytes=", 6) == 0) {
            uint64_t v = 0;
            const char *q = p + 6;
            if (q == param_end)
                return -1;
            for (; q < param_end; ++q) {
                if (*q < '0' || *q > '9')
                    return -1;
                v = v * 10 + (*q - '0');
                if (v > MAX_DOWNLOAD_BYTES)
                    return -1;
            }
            *out = v;
            return 0;
        }
        p = param_end + 1;
    }
    return -1;
}

static int is_method(h2o_req_t *req, const char *method)
{
    return h2o_memis(req->method.base, req->method.len, method, strlen(method));
}

static void send_simple(h2o_req_t *req, int status, const char *reason, const char *content_type, const char *body)
{
    req->res.status = status;
    req->res.reason = reason;
    add_common_headers(req);
    if (content_type != NULL)
        h2o_add_header(&req->pool, &req->res.headers, H2O_TOKEN_CONTENT_TYPE, NULL, content_type, strlen(content_type));
    if (body == NULL)
        body = "";
    if (status != 204)
        req->res.content_length = strlen(body);
    h2o_send_inline(req, body, strlen(body));
}

/* ---------------------------------------------------------------------------------------------------------------------------- */
/* GET /__down?bytes=N */

struct download_generator_t {
    h2o_generator_t super;
    uint64_t remaining;
};

static void download_send_next(struct download_generator_t *self, h2o_req_t *req)
{
    size_t len = self->remaining < DOWNLOAD_CHUNK_SIZE ? (size_t)self->remaining : DOWNLOAD_CHUNK_SIZE;
    self->remaining -= len;
    h2o_iovec_t buf = h2o_iovec_init(download_chunk, len);
    h2o_send(req, &buf, 1, self->remaining == 0 ? H2O_SEND_STATE_FINAL : H2O_SEND_STATE_IN_PROGRESS);
}

static void download_on_proceed(h2o_generator_t *_self, h2o_req_t *req)
{
    download_send_next((struct download_generator_t *)_self, req);
}

static int on_req_down(h2o_handler_t *self, h2o_req_t *req)
{
    if (is_method(req, "OPTIONS"))
        return -1; /* handled by the CORS handler */
    if (!(is_method(req, "GET") || is_method(req, "HEAD"))) {
        send_simple(req, 405, "Method Not Allowed", "text/plain", "method not allowed\n");
        return 0;
    }

    uint64_t bytes;
    if (parse_bytes_param(req, &bytes) != 0) {
        send_simple(req, 400, "Bad Request", "text/plain", "missing or invalid bytes parameter\n");
        return 0;
    }

    req->res.status = 200;
    req->res.reason = "OK";
    req->res.content_length = bytes;
    add_common_headers(req);
    h2o_add_header(&req->pool, &req->res.headers, H2O_TOKEN_CONTENT_TYPE, NULL, H2O_STRLIT("application/octet-stream"));

    struct download_generator_t *gen = h2o_mem_alloc_pool(&req->pool, *gen, 1);
    gen->super = (h2o_generator_t){.proceed = download_on_proceed, .stop = NULL};
    gen->remaining = bytes;
    h2o_start_response(req, &gen->super);
    if (bytes == 0 || is_method(req, "HEAD")) {
        h2o_send(req, NULL, 0, H2O_SEND_STATE_FINAL);
    } else {
        download_send_next(gen, req);
    }
    return 0;
}

/* ---------------------------------------------------------------------------------------------------------------------------- */
/* POST /__up */

struct upload_ctx_t {
    h2o_req_t *req;
    uint64_t received;
};

static void upload_respond(h2o_req_t *req)
{
    send_simple(req, 200, "OK", "text/plain", NULL);
}

/* Receives request body chunks (via `req->entity`) when the protocol layer streams the request body. */
static int upload_on_write_req(void *_ctx, int is_end_stream)
{
    struct upload_ctx_t *ctx = _ctx;
    h2o_req_t *req = ctx->req;

    ctx->received += req->entity.len; /* discard the data */
    if (is_end_stream) {
        req->write_req.cb = NULL;
        upload_respond(req);
    } else {
        req->proceed_req(req, NULL); /* ask for more */
    }
    return 0;
}

static int on_req_up(h2o_handler_t *self, h2o_req_t *req)
{
    if (is_method(req, "OPTIONS"))
        return -1;
    if (!(is_method(req, "POST") || is_method(req, "PUT"))) {
        send_simple(req, 405, "Method Not Allowed", "text/plain", "method not allowed\n");
        return 0;
    }

    if (req->proceed_req == NULL) {
        /* request body has been received in full (or there was none) */
        upload_respond(req);
        return 0;
    }

    /* streaming: consume what has been received so far, then keep reading */
    struct upload_ctx_t *ctx = h2o_mem_alloc_pool(&req->pool, *ctx, 1);
    ctx->req = req;
    ctx->received = 0;
    req->write_req.cb = upload_on_write_req;
    req->write_req.ctx = ctx;
    return upload_on_write_req(ctx, 0);
}

/* ---------------------------------------------------------------------------------------------------------------------------- */
/* POST /__results, and CORS preflight */

static int on_req_results(h2o_handler_t *self, h2o_req_t *req)
{
    if (is_method(req, "OPTIONS"))
        return -1;
    send_simple(req, 200, "OK", "application/json", "{}");
    return 0;
}

static int on_req_cors_preflight(h2o_handler_t *self, h2o_req_t *req)
{
    if (!is_method(req, "OPTIONS"))
        return -1;
    h2o_add_header_by_str(&req->pool, &req->res.headers, H2O_STRLIT("access-control-allow-methods"), 0, NULL,
                          H2O_STRLIT("GET, HEAD, POST, PUT, OPTIONS"));
    h2o_add_header_by_str(&req->pool, &req->res.headers, H2O_STRLIT("access-control-allow-headers"), 0, NULL, H2O_STRLIT("*"));
    h2o_add_header_by_str(&req->pool, &req->res.headers, H2O_STRLIT("access-control-max-age"), 0, NULL, H2O_STRLIT("86400"));
    send_simple(req, 204, "No Content", NULL, NULL);
    return 0;
}

/* ---------------------------------------------------------------------------------------------------------------------------- */

static h2o_handler_t *register_handler(h2o_pathconf_t *pathconf, int (*on_req)(h2o_handler_t *, h2o_req_t *), int streaming)
{
    h2o_handler_t *handler = h2o_create_handler(pathconf, sizeof(*handler));
    handler->on_req = on_req;
    handler->supports_request_streaming = streaming;
    return handler;
}

static void usage(const char *cmd, const bench_listen_opts_t *opts)
{
    fprintf(stderr, "Usage: %s [options]\n", cmd);
    bench_print_listen_usage(opts);
    fprintf(stderr, "  --docroot DIR        serve static files from DIR at / (optional)\n"
                    "  --alt-svc            advertise HTTP/3 via the Alt-Svc response header\n"
                    "  --no-access-log      do not log requests\n");
    exit(1);
}

int main(int argc, char **argv)
{
    bench_listen_opts_t opts = {.name = "speedtest-server", .default_host = "198.18.2.2", .default_port = 8443, .cpu = -1, .enable_h3 = 1};
    const char *docroot = NULL;
    int alt_svc = 0, access_log = 1;

    bench_set_log_name(opts.name);
    for (int i = 1; i < argc; ++i) {
        if (bench_parse_listen_opt(&opts, argc, argv, &i))
            continue;
        if (strcmp(argv[i], "--docroot") == 0 && i + 1 < argc) {
            docroot = argv[++i];
        } else if (strcmp(argv[i], "--alt-svc") == 0) {
            alt_svc = 1;
        } else if (strcmp(argv[i], "--no-access-log") == 0) {
            access_log = 0;
        } else {
            usage(argv[0], &opts);
        }
    }

    bench_setup_signals();
    bench_pin_cpu(opts.name, opts.cpu);
    memset(download_chunk, '0', sizeof(download_chunk)); /* the real service responds with ASCII zeros as well */
    if (alt_svc && opts.enable_h3) {
        char *v = malloc(64);
        snprintf(v, 64, "h3=\":%u\"; ma=86400", opts.num_listen != 0 ? opts.listen[0].port : opts.default_port);
        alt_svc_value = v;
    }

    h2o_globalconf_t config;
    h2o_config_init(&config);
    config.server_name = h2o_iovec_init(H2O_STRLIT("speedtest-server (h2o)"));
    config.max_request_entity_size = SIZE_MAX; /* uploads are streamed and discarded */
    h2o_hostconf_t *hostconf = h2o_config_register_host(&config, h2o_iovec_init(H2O_STRLIT("default")), 65535);

    /* request log: one line per request, emitted when the response completes */
    const char *log_fmt = access_log ? "request %H %h \"%m %U%q\" status=%s req_body=%{request-body-bytes}x resp_body=%b "
                                       "duration=%{duration}x"
                                     : NULL;

    struct {
        const char *path;
        int (*on_req)(h2o_handler_t *, h2o_req_t *);
        int streaming;
    } routes[] = {
        {"/__down", on_req_down, 0},
        {"/__up", on_req_up, 1},
        {"/__results", on_req_results, 0},
    };
    for (size_t i = 0; i != sizeof(routes) / sizeof(routes[0]); ++i) {
        h2o_pathconf_t *pathconf = h2o_config_register_path(hostconf, routes[i].path, 0);
        register_handler(pathconf, routes[i].on_req, routes[i].streaming);
        register_handler(pathconf, on_req_cors_preflight, 0);
        if (log_fmt != NULL)
            bench_register_request_logger(pathconf, log_fmt);
    }
    {
        h2o_pathconf_t *pathconf = h2o_config_register_path(hostconf, "/", 0);
        register_handler(pathconf, on_req_cors_preflight, 0);
        if (docroot != NULL) {
            struct stat st;
            if (stat(docroot, &st) != 0 || !S_ISDIR(st.st_mode)) {
                fprintf(stderr, "--docroot %s is not a directory\n", docroot);
                exit(1);
            }
            /* CORS on static files, so a page served from another origin can import the speed test client from here
             * (module scripts are always fetched in CORS mode) */
            static h2o_iovec_t acao_name = {H2O_STRLIT("access-control-allow-origin")};
            static h2o_headers_command_arg_t acao_arg = {&acao_name, {H2O_STRLIT("*")}};
            static h2o_headers_command_t static_headers[] = {
                {H2O_HEADERS_CMD_SET, &acao_arg, 1, H2O_HEADERS_CMD_WHEN_FINAL},
                {H2O_HEADERS_CMD_NULL},
            };
            h2o_headers_register(pathconf, static_headers);
            h2o_file_register(pathconf, docroot, NULL, NULL, 0);
        }
        if (log_fmt != NULL)
            bench_register_request_logger(pathconf, log_fmt);
    }

    h2o_context_t ctx;
    h2o_context_init(&ctx, h2o_evloop_create(), &config);
    bench_start_listeners(&ctx, &config, &opts);

    /* h2o_evloop_run returns non-zero when interrupted (e.g. EINTR from a debugger, profiler or SIGSTOP/SIGCONT); keep going,
     * like h2o's standalone server does. Termination is handled by the signal handlers in bench_setup_signals. */
    for (;;)
        h2o_evloop_run(ctx.loop, INT32_MAX);
    return 0;
}
