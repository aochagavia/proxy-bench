/*
 * Shared plumbing for the libh2o-based speed test server and CONNECT proxy:
 * TLS (TCP via OpenSSL, QUIC via picotls), listeners, CPU pinning and logging.
 */
#ifndef PROXY_BENCH_COMMON_H
#define PROXY_BENCH_COMMON_H

#include <stdarg.h>
#include <stddef.h>
#include "h2o.h"
#include "h2o/http3_server.h"

#define BENCH_MAX_LISTEN 8

typedef struct {
    const char *name; /* program name, used in log lines */
    struct {
        const char *host;
        unsigned short port;
    } listen[BENCH_MAX_LISTEN]; /* addresses to listen on, each on TCP and UDP */
    size_t num_listen;
    const char *default_host;    /* used when no --listen is given (see scripts/setup-addresses.sh) */
    unsigned short default_port; /* used when no --listen is given */
    const char *cert_file; /* PEM certificate */
    const char *key_file;  /* PEM private key */
    int cpu;               /* CPU to pin to, -1 = don't pin */
    int enable_h3;         /* listen for HTTP/3 on UDP */
    /* QUIC packet size to send before anything is known about the path, 0 = quicly's default (1280). quicly does no PMTUD: it
     * only raises this to the size of the client's largest Initial packet, and never above it later on. */
    unsigned initial_udp_payload;
} bench_listen_opts_t;

/**
 * Pins the calling thread (and threads it spawns later) to `cpu`. Exits on failure.
 */
void bench_pin_cpu(const char *name, int cpu);

/**
 * Prints a log line to stdout, prefixed with an ISO-8601 timestamp (local time, microseconds) and the program name.
 */
void bench_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
void bench_set_log_name(const char *name);

/**
 * Registers a request logger on `pathconf` that emits one line per request via `bench_log`, when the request completes. `fmt`
 * uses h2o's access log format syntax (https://h2o.examp1e.net/configure/access_log_directives.html).
 */
void bench_register_request_logger(h2o_pathconf_t *pathconf, const char *fmt);

/**
 * Sets up TLS (TCP + QUIC) and starts the TCP and UDP listeners for the given context. Must be called after `h2o_context_init`.
 */
void bench_start_listeners(h2o_context_t *ctx, h2o_globalconf_t *globalconf, const bench_listen_opts_t *opts);

/**
 * Returns a human readable HTTP version string for the request (e.g. "HTTP/2").
 */
const char *bench_http_version(int version);

/**
 * Formats the peer address of the connection to `buf` as "ip:port" (or "[ip]:port").
 */
const char *bench_peer_addr(h2o_conn_t *conn, char *buf, size_t bufsz);

/**
 * Parses common CLI options. Returns 1 if the option at argv[*i] was consumed (advancing *i if it took an argument), 0 otherwise.
 */
int bench_parse_listen_opt(bench_listen_opts_t *opts, int argc, char **argv, int *i);
void bench_print_listen_usage(const bench_listen_opts_t *opts);

/**
 * Milliseconds elapsed since `since`.
 */
double bench_ms_since(struct timeval since);

/**
 * Installs SIGINT/SIGTERM handlers that exit cleanly, and ignores SIGPIPE.
 */
void bench_setup_signals(void);

#endif
