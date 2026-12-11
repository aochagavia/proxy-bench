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

/* socket options for a kind of TCP connection, see bench_listen_opts_t.accepted_tcp */
typedef struct {
    int rcvbuf, notsent_lowat;
} bench_tcp_sockopts_t;

typedef struct {
    const char *name;    /* program name, used in log lines */
    const char *host;    /* address to listen on, TCP and UDP (set up by netsim/netsim.py) */
    unsigned short port;
    const char *cert_file; /* PEM certificate */
    const char *key_file;  /* PEM private key */
    int cpu;               /* CPU to pin to, -1 = don't pin */
    /* QUIC packet size to send before anything is known about the path, 0 = quicly's default (1280). quicly does no PMTUD: it
     * only raises this to the size of the client's largest Initial packet, and never above it later on. */
    unsigned initial_udp_payload;
    /* path of the unix socket serving GET /__stats over plain HTTP/1.1, the per-connection QUIC and TCP stats (see
     * bench_start_listeners); NULL = none. A unix socket, rather than a port on `host`, keeps the stats requests off the simulated
     * links, so they don't add to the counters they report. */
    const char *stats_socket;
    /* Socket options for the TCP connections this program accepts (from clients) and opens (the proxy's CONNECT tunnels to
     * origins), to prevent buffer bloat; 0 = the kernel's default.
     *
     * - SO_RCVBUF (default: receive autotuning) caps the receive window, and with it how much the peer keeps in flight, which in
     *   turn keeps the peer's send buffer from growing. Like any SO_RCVBUF, the kernel doubles it and turns autotuning off for
     *   the socket.
     * - TCP_NOTSENT_LOWAT (default: no limit) caps the data written to the socket but not yet sent, so that data waits in h2o
     *   instead, where HTTP/2 can still schedule other streams ahead of it, and where flow control keeps it bounded. */
    bench_tcp_sockopts_t accepted_tcp, outgoing_tcp;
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
 * Sets up TLS (TCP + QUIC) and starts the TCP (HTTP/2) and UDP (HTTP/3) listeners for the given context. Must be called after `h2o_context_init`.
 *
 * Also starts the stats listener (plain HTTP/1.1 on the unix socket opts->stats_socket, if set), whose GET /__stats returns JSON with the
 * counters of each connection: quicly's for the accepted HTTP/3 connections, and the kernel's tcp_info for the TCP connections
 * (the accepted ones and the outgoing ones, such as the proxy's CONNECT tunnels to origins). It
 * lists the open connections and the most recently closed ones (with their final counters). QUIC and TCP connections share one
 * id sequence, and the optional `?since=ID` returns only connections with an id above ID. Each closed connection is logged as
 * well (`quic-conn-closed ...`, `tcp-conn-closed ...`). TCP connections are seen through hooks in h2o's evloop
 * (patches/h2o-06-socket-hooks.patch).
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
 * Parses the options shared by both programs (--cert, --key, --cpu). Returns 1 if the option at argv[*i] was consumed (advancing
 * *i past its argument), 0 otherwise.
 */
int bench_parse_common_opt(bench_listen_opts_t *opts, int argc, char **argv, int *i);
void bench_print_common_usage(void);

/**
 * Milliseconds elapsed since `since`.
 */
double bench_ms_since(struct timeval since);

/**
 * Installs SIGINT/SIGTERM handlers that exit cleanly, and ignores SIGPIPE.
 */
void bench_setup_signals(void);

#endif
