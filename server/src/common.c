#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <float.h>
#include <inttypes.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#include <openssl/err.h>
#include <openssl/pem.h>
#include <openssl/ssl.h>
#include "picotls.h"
#include "picotls/openssl.h"
#include "picotls/fusion.h"
#include "quicly.h"
#include "quicly/defaults.h"
#include "h2o.h"
#include "h2o/http3_common.h"
#include "h2o/http3_server.h"
#include "common.h"

static const char *log_name = "bench";

void bench_set_log_name(const char *name)
{
    log_name = name;
}

void bench_log(const char *fmt, ...)
{
    struct timespec ts;
    struct tm tm;
    char tsbuf[32], tzbuf[8], line[2048];
    va_list args;

    clock_gettime(CLOCK_REALTIME, &ts);
    localtime_r(&ts.tv_sec, &tm);
    strftime(tsbuf, sizeof(tsbuf), "%Y-%m-%dT%H:%M:%S", &tm);
    strftime(tzbuf, sizeof(tzbuf), "%z", &tm);

    int off = snprintf(line, sizeof(line), "%s.%06ld%s [%s] ", tsbuf, ts.tv_nsec / 1000, tzbuf, log_name);
    va_start(args, fmt);
    off += vsnprintf(line + off, sizeof(line) - off, fmt, args);
    va_end(args);
    if (off >= (int)sizeof(line) - 1)
        off = sizeof(line) - 2;
    line[off++] = '\n';
    /* single write(2), so that lines are never interleaved */
    (void)!write(STDOUT_FILENO, line, off);
}

static void fatal(const char *fmt, ...) __attribute__((format(printf, 1, 2), noreturn));
static void fatal(const char *fmt, ...)
{
    va_list args;
    fprintf(stderr, "[%s] fatal: ", log_name);
    va_start(args, fmt);
    vfprintf(stderr, fmt, args);
    va_end(args);
    fputc('\n', stderr);
    exit(1);
}

struct request_logger_t {
    h2o_logger_t super;
    h2o_logconf_t *logconf;
};

static void on_log_access(h2o_logger_t *_self, h2o_req_t *req)
{
    struct request_logger_t *self = (void *)_self;
    char buf[4096];
    size_t len = sizeof(buf);
    char *line = h2o_log_request(self->logconf, req, &len, buf);
    while (len != 0 && line[len - 1] == '\n')
        --len;
    bench_log("%.*s", (int)len, line);
    if (line != buf)
        free(line);
}

void bench_register_request_logger(h2o_pathconf_t *pathconf, const char *fmt)
{
    char errbuf[256];
    struct request_logger_t *self = (void *)h2o_create_logger(pathconf, sizeof(*self));
    self->super.log_access = on_log_access;
    if ((self->logconf = h2o_logconf_compile(fmt, H2O_LOGCONF_ESCAPE_APACHE, errbuf)) == NULL)
        fatal("invalid log format: %s", errbuf);
}

void bench_pin_cpu(const char *name, int cpu)
{
    if (cpu < 0)
        return;
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(cpu, &set);
    if (sched_setaffinity(0, sizeof(set), &set) != 0)
        fatal("failed to pin %s to CPU %d: %s", name, cpu, strerror(errno));
    bench_log("pinned to CPU %d", cpu);
}

const char *bench_http_version(int version)
{
    switch (version) {
    case 0x200:
        return "HTTP/2";
    case 0x300:
        return "HTTP/3";
    default:
        return "HTTP/?";
    }
}

static const char *format_sockaddr(const struct sockaddr *sa, socklen_t salen, char *buf, size_t bufsz)
{
    char host[NI_MAXHOST];

    if (salen == 0 || h2o_socket_getnumerichost(sa, salen, host) == SIZE_MAX) {
        snprintf(buf, bufsz, "?");
        return buf;
    }
    int32_t port = h2o_socket_getport(sa);
    if (sa->sa_family == AF_INET6) {
        snprintf(buf, bufsz, "[%s]:%d", host, (int)port);
    } else {
        snprintf(buf, bufsz, "%s:%d", host, (int)port);
    }
    return buf;
}

const char *bench_peer_addr(h2o_conn_t *conn, char *buf, size_t bufsz)
{
    struct sockaddr_storage ss;
    socklen_t sslen = conn->callbacks->get_peername(conn, (void *)&ss);
    return format_sockaddr((void *)&ss, sslen, buf, bufsz);
}

double bench_ms_since(struct timeval since)
{
    struct timeval now;
    gettimeofday(&now, NULL);
    return (now.tv_sec - since.tv_sec) * 1000.0 + (now.tv_usec - since.tv_usec) / 1000.0;
}

/* the stats listener's unix socket (see start_stats_listener), removed on exit */
static const char *stats_socket_path;

static void on_terminate(int signo)
{
    /* async-signal-safe exit; nothing to flush as logging uses write(2) */
    static const char msg[] = "terminating\n";
    (void)!write(STDOUT_FILENO, msg, sizeof(msg) - 1);
    if (stats_socket_path != NULL)
        unlink(stats_socket_path);
    _exit(0);
}

void bench_setup_signals(void)
{
    signal(SIGPIPE, SIG_IGN);
    signal(SIGINT, on_terminate);
    signal(SIGTERM, on_terminate);
}

/* ---------------------------------------------------------------------------------------------------------------------------- */
/* CLI */

void bench_print_common_usage(void)
{
    fprintf(stderr, "  --cert FILE          PEM certificate (required)\n"
                    "  --key FILE           PEM private key (required)\n"
                    "  --cpu N              pin the process to CPU N (default: don't pin)\n");
}

int bench_parse_common_opt(bench_listen_opts_t *opts, int argc, char **argv, int *i)
{
    const char *arg = argv[*i];
    const char **dest_str = NULL;
    if (strcmp(arg, "--cert") == 0) {
        dest_str = &opts->cert_file;
    } else if (strcmp(arg, "--key") == 0) {
        dest_str = &opts->key_file;
    } else if (strcmp(arg, "--cpu") != 0) {
        return 0;
    }
    if (*i + 1 >= argc)
        fatal("option %s requires an argument", arg);
    const char *value = argv[++*i];
    if (dest_str != NULL) {
        *dest_str = value;
    } else {
        opts->cpu = atoi(value);
    }
    return 1;
}

/* ---------------------------------------------------------------------------------------------------------------------------- */
/* TLS */

static EVP_PKEY *load_private_key(const char *path)
{
    FILE *fp;
    EVP_PKEY *pkey;
    if ((fp = fopen(path, "rb")) == NULL)
        fatal("failed to open %s: %s", path, strerror(errno));
    pkey = PEM_read_PrivateKey(fp, NULL, NULL, NULL);
    fclose(fp);
    if (pkey == NULL)
        fatal("failed to load private key from %s", path);
    return pkey;
}

static X509 *load_certificate(const char *path)
{
    FILE *fp;
    X509 *cert;
    if ((fp = fopen(path, "rb")) == NULL)
        fatal("failed to open %s: %s", path, strerror(errno));
    cert = PEM_read_X509(fp, NULL, NULL, NULL);
    fclose(fp);
    if (cert == NULL)
        fatal("failed to load certificate from %s", path);
    return cert;
}

/* HTTP/1.1 is not supported: over TCP, only HTTP/2 is served. h2o serves HTTP/1.1 whenever ALPN does not select h2, so both
 * callbacks below abort the handshake with a no_application_protocol alert unless the client offers h2. */
static int on_alpn_select(SSL *ssl, const unsigned char **out, unsigned char *outlen, const unsigned char *in, unsigned int inlen,
                          void *arg)
{
    static const unsigned char h2[] = "\x02h2";
    if (SSL_select_next_proto((unsigned char **)out, outlen, h2, sizeof(h2) - 1, in, inlen) != OPENSSL_NPN_NEGOTIATED) {
        bench_log("refused TLS connection: the client did not offer h2 via ALPN (HTTP/1.1 is not supported)");
        return SSL_TLSEXT_ERR_ALERT_FATAL;
    }
    return SSL_TLSEXT_ERR_OK;
}

/* the ALPN callback is not called at all if the ClientHello has no ALPN extension */
static int on_client_hello(SSL *ssl, int *al, void *arg)
{
    const unsigned char *ext;
    size_t extlen;
    if (!SSL_client_hello_get0_ext(ssl, TLSEXT_TYPE_application_layer_protocol_negotiation, &ext, &extlen)) {
        bench_log("refused TLS connection: the client sent no ALPN (HTTP/1.1 is not supported)");
        *al = SSL_AD_NO_APPLICATION_PROTOCOL;
        return SSL_CLIENT_HELLO_ERROR;
    }
    return SSL_CLIENT_HELLO_SUCCESS;
}

static SSL_CTX *setup_openssl(const bench_listen_opts_t *opts)
{
    SSL_CTX *ssl_ctx = SSL_CTX_new(TLS_server_method());
    SSL_CTX_set_min_proto_version(ssl_ctx, TLS1_2_VERSION);
    SSL_CTX_set_options(ssl_ctx, SSL_OP_NO_COMPRESSION | SSL_OP_NO_RENEGOTIATION);
    if (SSL_CTX_use_certificate_chain_file(ssl_ctx, opts->cert_file) != 1)
        fatal("failed to load certificate chain from %s", opts->cert_file);
    if (SSL_CTX_use_PrivateKey_file(ssl_ctx, opts->key_file, SSL_FILETYPE_PEM) != 1)
        fatal("failed to load private key from %s", opts->key_file);
    SSL_CTX_set_client_hello_cb(ssl_ctx, on_client_hello, NULL);
    SSL_CTX_set_alpn_select_cb(ssl_ctx, on_alpn_select, NULL);
    return ssl_ctx;
}

/* ALPN selection for QUIC: accept any of the HTTP/3 ALPN identifiers h2o supports ("h3", plus legacy drafts) */
static int on_client_hello_quic(ptls_on_client_hello_t *self, ptls_t *tls, ptls_on_client_hello_parameters_t *params)
{
    for (size_t i = 0; i != sizeof(h2o_http3_alpn) / sizeof(h2o_http3_alpn[0]); ++i) {
        for (size_t j = 0; j != params->negotiated_protocols.count; ++j) {
            if (h2o_memis(h2o_http3_alpn[i].base, h2o_http3_alpn[i].len, params->negotiated_protocols.list[j].base,
                          params->negotiated_protocols.list[j].len))
                return ptls_set_negotiated_protocol(tls, (const char *)h2o_http3_alpn[i].base, h2o_http3_alpn[i].len);
        }
    }
    return PTLS_ALERT_NO_APPLICATION_PROTOCOL;
}

static ptls_context_t *setup_picotls(const bench_listen_opts_t *opts)
{
    static ptls_on_client_hello_t on_client_hello = {on_client_hello_quic};
    static ptls_openssl_sign_certificate_t sign_certificate;
    static ptls_cipher_suite_t *cipher_suites[4];

    /* AES-GCM via fusion is significantly faster than OpenSSL for QUIC packet protection; this is what h2o's standalone server uses
     * as well */
    if (ptls_fusion_is_supported_by_cpu()) {
        static ptls_cipher_suite_t aes128 = {PTLS_CIPHER_SUITE_AES_128_GCM_SHA256, &ptls_fusion_aes128gcm, &ptls_openssl_sha256,
                                             PTLS_CIPHER_SUITE_NAME_AES_128_GCM_SHA256},
                                   aes256 = {PTLS_CIPHER_SUITE_AES_256_GCM_SHA384, &ptls_fusion_aes256gcm, &ptls_openssl_sha384,
                                             PTLS_CIPHER_SUITE_NAME_AES_256_GCM_SHA384};
        cipher_suites[0] = &aes128;
        cipher_suites[1] = &aes256;
        cipher_suites[2] = &ptls_openssl_chacha20poly1305sha256;
        cipher_suites[3] = NULL;
    } else {
        cipher_suites[0] = &ptls_openssl_aes128gcmsha256;
        cipher_suites[1] = &ptls_openssl_aes256gcmsha384;
        cipher_suites[2] = &ptls_openssl_chacha20poly1305sha256;
        cipher_suites[3] = NULL;
    }

    ptls_context_t *ctx = h2o_mem_alloc(sizeof(*ctx));
    *ctx = (ptls_context_t){
        .random_bytes = ptls_openssl_random_bytes,
        .get_time = &ptls_get_time,
        .key_exchanges = ptls_openssl_key_exchanges,
        .cipher_suites = cipher_suites,
        .on_client_hello = &on_client_hello,
        .sign_certificate = &sign_certificate.super,
    };

    EVP_PKEY *pkey = load_private_key(opts->key_file);
    if (ptls_openssl_init_sign_certificate(&sign_certificate, pkey) != 0)
        fatal("unsupported private key type in %s", opts->key_file);
    EVP_PKEY_free(pkey);

    X509 *cert = load_certificate(opts->cert_file);
    if (ptls_openssl_load_certificates(ctx, cert, NULL) != 0)
        fatal("failed to load certificate into picotls: %s", opts->cert_file);
    X509_free(cert);

    quicly_amend_ptls_context(ctx);
    return ctx;
}

/* ---------------------------------------------------------------------------------------------------------------------------- */
/* listeners */

static h2o_accept_ctx_t accept_ctx;

static void on_tcp_accept(h2o_socket_t *listener, const char *err)
{
    h2o_socket_t *sock;
    if (err != NULL)
        return;
    /* drain the accept queue */
    while ((sock = h2o_evloop_socket_accept(listener)) != NULL)
        h2o_accept(&accept_ctx, sock);
}

static struct addrinfo *resolve_listen_addr(const char *host, unsigned short port, int socktype)
{
    struct addrinfo hints = {.ai_socktype = socktype, .ai_flags = AI_PASSIVE | AI_NUMERICSERV}, *res;
    char portstr[8];
    snprintf(portstr, sizeof(portstr), "%u", port);
    int err = getaddrinfo(host, portstr, &hints, &res);
    if (err != 0)
        fatal("failed to resolve listen address %s:%s: %s", host, portstr, gai_strerror(err));
    return res;
}

static int open_tcp_listener(const char *host, unsigned short port)
{
    struct addrinfo *ai = resolve_listen_addr(host, port, SOCK_STREAM);
    int fd, on = 1;
    if ((fd = socket(ai->ai_family, SOCK_STREAM | SOCK_CLOEXEC, 0)) == -1)
        fatal("socket(TCP) failed: %s", strerror(errno));
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &on, sizeof(on));
    if (ai->ai_family == AF_INET6)
        setsockopt(fd, IPPROTO_IPV6, IPV6_V6ONLY, &on, sizeof(on));
#ifdef TCP_FASTOPEN
    int qlen = 256;
    setsockopt(fd, IPPROTO_TCP, TCP_FASTOPEN, &qlen, sizeof(qlen));
#endif
    if (bind(fd, ai->ai_addr, ai->ai_addrlen) != 0 || listen(fd, SOMAXCONN) != 0)
        fatal("failed to listen on TCP %s:%u: %s%s", host, port, strerror(errno),
              errno == EADDRNOTAVAIL ? " (the address is set up by netsim/netsim.py apply)" : "");
    freeaddrinfo(ai);
    return fd;
}

static int open_udp_listener(const char *host, unsigned short port)
{
    struct addrinfo *ai = resolve_listen_addr(host, port, SOCK_DGRAM);
    int fd, on = 1;
    if ((fd = socket(ai->ai_family, SOCK_DGRAM | SOCK_CLOEXEC, 0)) == -1)
        fatal("socket(UDP) failed: %s", strerror(errno));
    /* h2o needs the destination address of each datagram (same as the standalone server's set_quic_sockopts) */
    if (ai->ai_family == AF_INET) {
        if (setsockopt(fd, IPPROTO_IP, IP_PKTINFO, &on, sizeof(on)) != 0)
            fatal("failed to set IP_PKTINFO: %s", strerror(errno));
        setsockopt(fd, IPPROTO_IP, IP_RECVTOS, &on, sizeof(on));
    } else {
        setsockopt(fd, IPPROTO_IPV6, IPV6_V6ONLY, &on, sizeof(on));
        if (setsockopt(fd, IPPROTO_IPV6, IPV6_RECVPKTINFO, &on, sizeof(on)) != 0)
            fatal("failed to set IPV6_RECVPKTINFO: %s", strerror(errno));
        setsockopt(fd, IPPROTO_IPV6, IPV6_RECVTCLASS, &on, sizeof(on));
    }
    /* large socket buffers to avoid drops at high throughput (capped by net.core.{r,w}mem_max) */
    int bufsz = 16 * 1024 * 1024;
    setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &bufsz, sizeof(bufsz));
    setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &bufsz, sizeof(bufsz));
    if (bind(fd, ai->ai_addr, ai->ai_addrlen) != 0)
        fatal("failed to bind UDP %s:%u: %s", host, port, strerror(errno));
    freeaddrinfo(ai);
    return fd;
}

/* h2o's HTTP/3 server periodically sends NEW_TOKEN frames (resumption tokens carrying the bandwidth estimate, see "jumpstart"), so
 * a token generator must be provided, like h2o's standalone server does. Tokens are encrypted with a per-process key; we do not
 * accept tokens presented by clients (on_quic_accept passes none to h2o), so they are only ever produced. */
static ptls_aead_context_t *token_aead;

static quicly_error_t generate_resumption_token(quicly_generate_resumption_token_t *self, quicly_conn_t *conn, ptls_buffer_t *buf,
                                                quicly_address_token_plaintext_t *token)
{
    int ret;
    if ((ret = ptls_buffer_reserve(buf, 1)) != 0)
        return ret;
    buf->base[buf->off++] = 0; /* key id */
    return quicly_encrypt_address_token(ptls_openssl_random_bytes, token_aead, buf, buf->off - 1, token);
}

static quicly_generate_resumption_token_t resumption_token_generator = {generate_resumption_token};

/* ---------------------------------------------------------------------------------------------------------------------------- */
/* per-connection stats (GET /__stats on the stats listener): quicly's counters for the HTTP/3 connections, and the kernel's
 * tcp_info for the TCP connections (accepted ones, and the ones the proxy opens to origins for CONNECT) */

/* The connections GET /__stats can report: a ring indexed by id, so it holds the most recent MAX_TRACKED_CONNS. A connection still
 * open when its slot is reused is no longer reported. */
#define MAX_TRACKED_CONNS 1024

enum tracked_transport_t { TRACKED_QUIC = 1, TRACKED_TCP };

union tracked_stats_t {
    quicly_stats_t quic;
    struct tcp_info tcp;
};

struct tracked_conn_t {
    uint64_t id; /* 0 = unused slot */
    enum tracked_transport_t transport;
    int outgoing; /* opened by this program (the proxy's TCP connections to origins), rather than accepted */
    void *handle; /* the h2o_quic_conn_t (QUIC) or h2o_socket_t (TCP), NULL once closed */
    char peer[NI_MAXHOST + 8];
    uint64_t opened_at_ms, closed_at_ms; /* ms since the epoch; closed_at_ms is 0 while open */
    int has_final_stats;
    union tracked_stats_t final_stats; /* the counters at close */
};

static struct tracked_conn_t tracked_conns[MAX_TRACKED_CONNS];
static uint64_t next_conn_id = 1;
static h2o_http3_conn_callbacks_t tracked_conn_callbacks; /* H2O_HTTP3_CONN_CALLBACKS, with destroy_connection wrapped */
/* the TCP port of the listener, which tells accepted TCP connections from outgoing ones */
static unsigned short tracked_listen_port;
/* see bench_listen_opts_t.outgoing_tcp_rcvbuf and accepted_tcp_notsent_lowat */
static int outgoing_tcp_rcvbuf, accepted_tcp_notsent_lowat;

static uint64_t now_ms(void)
{
    struct timeval tv;
    gettimeofday(&tv, NULL);
    return (uint64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
}

static struct tracked_conn_t *track_conn(enum tracked_transport_t transport, void *handle)
{
    struct tracked_conn_t *t = &tracked_conns[next_conn_id % MAX_TRACKED_CONNS];
    *t = (struct tracked_conn_t){.id = next_conn_id++, .transport = transport, .handle = handle, .opened_at_ms = now_ms()};
    return t;
}

static struct tracked_conn_t *find_tracked_conn(void *handle)
{
    for (size_t i = 0; i != MAX_TRACKED_CONNS; ++i) {
        struct tracked_conn_t *t = &tracked_conns[i];
        if (t->id != 0 && t->handle == handle)
            return &tracked_conns[i];
    }
    return NULL;
}

static void track_quic_conn(h2o_quic_conn_t *conn, quicly_address_t *peer)
{
    struct tracked_conn_t *t = track_conn(TRACKED_QUIC, conn);
    socklen_t salen = peer->sa.sa_family == AF_INET6 ? sizeof(peer->sin6) : sizeof(peer->sin);
    format_sockaddr(&peer->sa, salen, t->peer, sizeof(t->peer));
}

static void on_tracked_conn_destroy(h2o_quic_conn_t *conn)
{
    struct tracked_conn_t *t = find_tracked_conn(conn);
    if (t != NULL) {
        t->handle = NULL;
        t->closed_at_ms = now_ms();
        t->has_final_stats = conn->quic != NULL && quicly_get_stats(conn->quic, &t->final_stats.quic) == 0;
        if (t->has_final_stats) {
            quicly_stats_t *s = &t->final_stats.quic;
            bench_log("quic-conn-closed id=%" PRIu64 " peer=%s packets_sent=%" PRIu64 " packets_lost=%" PRIu64
                      " packets_late_acked=%" PRIu64 " packets_received=%" PRIu64 " ptos=%" PRIu64 " smoothed_rtt_ms=%.3f",
                      t->id, t->peer, s->num_packets.sent, s->num_packets.lost, s->num_packets.late_acked,
                      s->num_packets.received, s->num_ptos, s->rtt.smoothed);
        }
    }
    H2O_HTTP3_CONN_CALLBACKS.super.destroy_connection(conn);
}

static int getsockopt_int(int fd, int level, int name)
{
    int v = -1;
    socklen_t len = sizeof(v);
    return getsockopt(fd, level, name, &v, &len) == 0 ? v : -1;
}

/* the peer of a TCP socket, once it is connected (an outgoing one isn't when it is created) */
static void fill_tcp_peer(struct tracked_conn_t *t, int fd)
{
    struct sockaddr_storage ss;
    socklen_t sslen = sizeof(ss);
    if (t->peer[0] == '\0' && fd != -1 && getpeername(fd, (void *)&ss, &sslen) == 0)
        format_sockaddr((void *)&ss, sslen, t->peer, sizeof(t->peer));
}

static int get_tcp_info(int fd, struct tcp_info *ti)
{
    socklen_t len = sizeof(*ti);
    memset(ti, 0, sizeof(*ti)); /* fields the kernel doesn't know stay zero */
    return fd != -1 && getsockopt(fd, IPPROTO_TCP, TCP_INFO, ti, &len) == 0;
}

/* h2o_socket_on_create_hook: tracks the TCP connections (but not the listeners, nor the stats listener's unix socket connections), and
 * sets the socket options of bench_listen_opts_t */
static void on_socket_create(h2o_socket_t *sock)
{
    int fd = h2o_socket_get_fd(sock), domain = getsockopt_int(fd, SOL_SOCKET, SO_DOMAIN);
    if (getsockopt_int(fd, SOL_SOCKET, SO_TYPE) != SOCK_STREAM || !(domain == AF_INET || domain == AF_INET6) ||
        getsockopt_int(fd, SOL_SOCKET, SO_ACCEPTCONN) != 0)
        return;
    struct sockaddr_storage ss;
    socklen_t sslen = sizeof(ss);
    if (getsockname(fd, (void *)&ss, &sslen) != 0)
        return;
    int32_t local_port = h2o_socket_getport((void *)&ss);
    struct tracked_conn_t *t = track_conn(TRACKED_TCP, sock);
    t->outgoing = local_port != tracked_listen_port;
    fill_tcp_peer(t, fd);

    if (t->outgoing && outgoing_tcp_rcvbuf != 0 &&
        setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &outgoing_tcp_rcvbuf, sizeof(outgoing_tcp_rcvbuf)) != 0)
        bench_log("failed to set SO_RCVBUF on an outgoing TCP connection: %s", strerror(errno));
    if (!t->outgoing && accepted_tcp_notsent_lowat != 0 &&
        setsockopt(fd, IPPROTO_TCP, TCP_NOTSENT_LOWAT, &accepted_tcp_notsent_lowat, sizeof(accepted_tcp_notsent_lowat)) != 0)
        bench_log("failed to set TCP_NOTSENT_LOWAT on an accepted TCP connection: %s", strerror(errno));
}

/* h2o_socket_on_dispose_hook: saves the final tcp_info of a tracked TCP connection */
static void on_socket_dispose(h2o_socket_t *sock)
{
    struct tracked_conn_t *t = find_tracked_conn(sock);
    if (t == NULL || t->transport != TRACKED_TCP)
        return;
    int fd = h2o_socket_get_fd(sock);
    fill_tcp_peer(t, fd);
    t->handle = NULL;
    t->closed_at_ms = now_ms();
    t->has_final_stats = get_tcp_info(fd, &t->final_stats.tcp);
    if (t->has_final_stats) {
        struct tcp_info *ti = &t->final_stats.tcp;
        bench_log("tcp-conn-closed id=%" PRIu64 " peer=%s outgoing=%d data_segs_out=%" PRIu32 " total_retrans=%" PRIu32
                  " dsack_dups=%" PRIu32 " data_segs_in=%" PRIu32 " rtt_ms=%.3f",
                  t->id, t->peer, t->outgoing, ti->tcpi_data_segs_out, ti->tcpi_total_retrans, ti->tcpi_dsack_dups,
                  ti->tcpi_data_segs_in, ti->tcpi_rtt / 1000.0);
    }
}

static void write_quicly_stats(FILE *fp, const quicly_stats_t *s)
{
    /* RTTs are in milliseconds (the minimum is null until the first sample), cwnd in bytes; everything else is one of quicly's
     * counters, named as quicly names them */
    fputs("{\"rtt.minimum\":", fp);
    if (s->rtt.minimum == FLT_MAX) {
        fputs("null", fp);
    } else {
        fprintf(fp, "%.3f", s->rtt.minimum);
    }
    fprintf(fp, ",\"rtt.smoothed\":%.3f,\"rtt.variance\":%.3f,\"cc.cwnd\":%" PRIu32 ",\"cc.num-loss-episodes\":%" PRIu32,
            s->rtt.smoothed, s->rtt.variance, s->cc.cwnd, s->cc.num_loss_episodes);
#define WRITE_COUNTER(field, name) fprintf(fp, ",\"" name "\":%" PRIu64, (uint64_t)s->field);
    QUICLY_STATS_FOREACH_COUNTERS(WRITE_COUNTER);
#undef WRITE_COUNTER
    fputc('}', fp);
}

static void write_tcp_info(FILE *fp, const struct tcp_info *ti)
{
    /* tcp_info's fields without the tcpi_ prefix, as `ss -ti` names most of them; RTTs are in milliseconds, cwnd in segments */
    fprintf(fp,
            "{\"state\":%u,\"ca_state\":%u,\"rtt\":%.3f,\"rttvar\":%.3f,\"min_rtt\":%.3f,\"snd_cwnd\":%" PRIu32
            ",\"snd_ssthresh\":%" PRIu32 ",\"snd_mss\":%" PRIu32 ",\"reordering\":%" PRIu32 ",\"segs_out\":%" PRIu32
            ",\"segs_in\":%" PRIu32 ",\"data_segs_out\":%" PRIu32 ",\"data_segs_in\":%" PRIu32 ",\"total_retrans\":%" PRIu32
            ",\"lost\":%" PRIu32 ",\"dsack_dups\":%" PRIu32 ",\"reord_seen\":%" PRIu32 ",\"rcv_ooopack\":%" PRIu32
            ",\"total_rto\":%u,\"total_rto_recoveries\":%u,\"bytes_sent\":%" PRIu64 ",\"bytes_retrans\":%" PRIu64
            ",\"bytes_acked\":%" PRIu64 ",\"bytes_received\":%" PRIu64 "}",
            ti->tcpi_state, ti->tcpi_ca_state, ti->tcpi_rtt / 1000.0, ti->tcpi_rttvar / 1000.0, ti->tcpi_min_rtt / 1000.0,
            ti->tcpi_snd_cwnd, ti->tcpi_snd_ssthresh, ti->tcpi_snd_mss, ti->tcpi_reordering, ti->tcpi_segs_out, ti->tcpi_segs_in,
            ti->tcpi_data_segs_out, ti->tcpi_data_segs_in, ti->tcpi_total_retrans, ti->tcpi_lost, ti->tcpi_dsack_dups,
            ti->tcpi_reord_seen, ti->tcpi_rcv_ooopack, (unsigned)ti->tcpi_total_rto, (unsigned)ti->tcpi_total_rto_recoveries,
            (uint64_t)ti->tcpi_bytes_sent, (uint64_t)ti->tcpi_bytes_retrans, (uint64_t)ti->tcpi_bytes_acked,
            (uint64_t)ti->tcpi_bytes_received);
}

/* the value of `since` in the query string, or 0 */
static uint64_t parse_since_param(h2o_req_t *req)
{
    if (req->query_at == SIZE_MAX)
        return 0;
    h2o_iovec_t query = h2o_iovec_init(req->path.base + req->query_at + 1, req->path.len - req->query_at - 1);
    const char *p = query.base, *end = query.base + query.len;
    while (p < end) {
        const char *amp = memchr(p, '&', end - p), *param_end = amp != NULL ? amp : end;
        if (param_end - p > 6 && memcmp(p, "since=", 6) == 0)
            return strtoull(h2o_strdup(&req->pool, p + 6, param_end - p - 6).base, NULL, 10);
        p = param_end + 1;
    }
    return 0;
}

static void write_tracked_conn(FILE *fp, struct tracked_conn_t *t)
{
    fprintf(fp, "{\"id\":%" PRIu64 ",\"transport\":\"%s\",\"outgoing\":%s,", t->id, t->transport == TRACKED_QUIC ? "quic" : "tcp",
            t->outgoing ? "true" : "false");
    union tracked_stats_t live;
    int has_stats = 0;
    if (t->handle != NULL) {
        if (t->transport == TRACKED_QUIC) {
            h2o_quic_conn_t *conn = t->handle;
            has_stats = conn->quic != NULL && quicly_get_stats(conn->quic, &live.quic) == 0;
        } else {
            int fd = h2o_socket_get_fd(t->handle);
            fill_tcp_peer(t, fd);
            has_stats = get_tcp_info(fd, &live.tcp);
        }
    } else if (t->has_final_stats) {
        live = t->final_stats;
        has_stats = 1;
    }
    fprintf(fp, "\"peer\":\"%s\",\"open\":%s,\"opened_at_ms\":%" PRIu64 ",\"closed_at_ms\":", t->peer[0] ? t->peer : "?",
            t->handle != NULL ? "true" : "false", t->opened_at_ms);
    if (t->closed_at_ms != 0) {
        fprintf(fp, "%" PRIu64, t->closed_at_ms);
    } else {
        fputs("null", fp);
    }
    fputs(",\"stats\":", fp);
    if (!has_stats) {
        fputs("null", fp);
    } else if (t->transport == TRACKED_QUIC) {
        write_quicly_stats(fp, &live.quic);
    } else {
        write_tcp_info(fp, &live.tcp);
    }
    fputc('}', fp);
}

static int on_req_stats(h2o_handler_t *self, h2o_req_t *req)
{
    if (!h2o_memis(req->method.base, req->method.len, H2O_STRLIT("GET")))
        return -1;
    uint64_t since = parse_since_param(req);

    char *body = NULL;
    size_t len = 0;
    FILE *fp = open_memstream(&body, &len);
    if (fp == NULL)
        return -1;
    fprintf(fp, "{\"program\":\"%s\",\"pid\":%d,\"now_ms\":%" PRIu64 ",\"next_id\":%" PRIu64 ",\"connections\":[", log_name,
            (int)getpid(), now_ms(), next_conn_id);
    uint64_t first_id = next_conn_id > MAX_TRACKED_CONNS ? next_conn_id - MAX_TRACKED_CONNS : 1;
    if (first_id <= since)
        first_id = since < next_conn_id ? since + 1 : next_conn_id; /* since may be UINT64_MAX */
    const char *sep = "";
    for (uint64_t id = first_id; id < next_conn_id; ++id) {
        struct tracked_conn_t *t = &tracked_conns[id % MAX_TRACKED_CONNS];
        if (t->id != id)
            continue;
        fputs(sep, fp);
        write_tracked_conn(fp, t);
        sep = ",";
    }
    fputs("]}\n", fp);
    fclose(fp);

    req->res.status = 200;
    req->res.reason = "OK";
    req->res.content_length = len;
    h2o_add_header(&req->pool, &req->res.headers, H2O_TOKEN_CONTENT_TYPE, NULL, H2O_STRLIT("application/json"));
    h2o_add_header(&req->pool, &req->res.headers, H2O_TOKEN_CACHE_CONTROL, NULL, H2O_STRLIT("no-store"));
    h2o_send_inline(req, body, len);
    free(body);
    return 0;
}

static h2o_globalconf_t stats_globalconf;
static h2o_accept_ctx_t stats_accept_ctx;

static void on_stats_accept(h2o_socket_t *listener, const char *err)
{
    h2o_socket_t *sock;
    if (err != NULL)
        return;
    while ((sock = h2o_evloop_socket_accept(listener)) != NULL)
        h2o_accept(&stats_accept_ctx, sock);
}

static int open_unix_listener(const char *path)
{
    struct sockaddr_un sa = {.sun_family = AF_UNIX};
    if (strlen(path) >= sizeof(sa.sun_path))
        fatal("unix socket path too long: %s", path);
    strcpy(sa.sun_path, path);
    int fd;
    if ((fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0)) == -1)
        fatal("socket(AF_UNIX) failed: %s", strerror(errno));
    /* a socket left behind by an earlier run that didn't exit cleanly */
    if (unlink(path) != 0 && errno != ENOENT)
        fatal("failed to remove %s: %s", path, strerror(errno));
    if (bind(fd, (void *)&sa, sizeof(sa)) != 0 || listen(fd, SOMAXCONN) != 0)
        fatal("failed to listen on %s: %s", path, strerror(errno));
    return fd;
}

static void start_stats_listener(h2o_context_t *ctx, const char *path)
{
    /* a configuration of its own, so that /__stats is served here only, and nothing else is */
    h2o_config_init(&stats_globalconf);
    h2o_hostconf_t *hostconf = h2o_config_register_host(&stats_globalconf, h2o_iovec_init(H2O_STRLIT("default")), 65535);
    h2o_pathconf_t *pathconf = h2o_config_register_path(hostconf, "/__stats", 0);
    h2o_handler_t *handler = h2o_create_handler(pathconf, sizeof(*handler));
    handler->on_req = on_req_stats;
    stats_accept_ctx.ctx = ctx;
    stats_accept_ctx.hosts = stats_globalconf.hosts; /* no ssl_ctx: plain HTTP/1.1 */

    int fd = open_unix_listener(path);
    stats_socket_path = path;
    h2o_socket_t *sock = h2o_evloop_socket_create(ctx->loop, fd, H2O_SOCKET_FLAG_DONT_READ);
    h2o_socket_read_start(sock, on_stats_accept);
    bench_log("serving connection stats on unix:%s (GET /__stats)", path);
}

static h2o_quic_conn_t *on_quic_accept(h2o_quic_ctx_t *_ctx, quicly_address_t *destaddr, quicly_address_t *srcaddr,
                                       quicly_decoded_packet_t *packet)
{
    h2o_http3_server_ctx_t *ctx = (void *)_ctx;
    h2o_http3_conn_t *conn = h2o_http3_server_accept(ctx, destaddr, srcaddr, packet, NULL, &tracked_conn_callbacks);
    if (conn == NULL || conn == &h2o_http3_accept_conn_closed)
        return NULL;
    if (&conn->super != &h2o_quic_accept_conn_decryption_failed)
        track_quic_conn(&conn->super, srcaddr);
    return &conn->super; /* may be &h2o_quic_accept_conn_decryption_failed, which the caller handles */
}

void bench_start_listeners(h2o_context_t *ctx, h2o_globalconf_t *globalconf, const bench_listen_opts_t *opts)
{
    if (opts->cert_file == NULL || opts->key_file == NULL)
        fatal("--cert and --key are required");

    tracked_conn_callbacks = H2O_HTTP3_CONN_CALLBACKS;
    tracked_conn_callbacks.super.destroy_connection = on_tracked_conn_destroy;
    if (opts->stats_socket != NULL || opts->outgoing_tcp_rcvbuf != 0 || opts->accepted_tcp_notsent_lowat != 0) {
        tracked_listen_port = opts->port;
        outgoing_tcp_rcvbuf = opts->outgoing_tcp_rcvbuf;
        accepted_tcp_notsent_lowat = opts->accepted_tcp_notsent_lowat;
        h2o_socket_on_create_hook = on_socket_create;
        h2o_socket_on_dispose_hook = on_socket_dispose;
    }

    accept_ctx.ctx = ctx;
    accept_ctx.hosts = globalconf->hosts;
    accept_ctx.ssl_ctx = setup_openssl(opts);

    /* QUIC context */
    quicly_context_t *qctx = h2o_mem_alloc(sizeof(*qctx));
    *qctx = quicly_spec_context;
    if (opts->initial_udp_payload != 0)
        qctx->initial_egress_max_udp_payload_size = (uint16_t)opts->initial_udp_payload;
    /* Pace packets, rather than sending each congestion window as a burst when an ACK opens it. Without pacing, a 50 ms RTT path
     * gives line-rate bursts and long silences, the bursts overflow the receive side at the end of slow start, and Reno spends the
     * rest of the transfer growing back one packet per RTT (direct HTTP/3 downloads went from ~250 to ~800 Mbit/s with pacing).
     * Congestion control stays quicly's default, Reno. egress[0] is the only egress profile in use (alt_egress_ratio is all
     * zeros). */
    qctx->egress[0].pacing = 1;
    qctx->tls = setup_picotls(opts);
    uint8_t secret[PTLS_SHA256_DIGEST_SIZE];
    ptls_openssl_random_bytes(secret, sizeof(secret));
    ptls_cipher_algorithm_t *cid_cipher = ptls_fusion_is_supported_by_cpu() ? &ptls_fusion_quiclb : &ptls_openssl_quiclb;
    qctx->cid_encryptor = quicly_new_default_cid_encryptor(cid_cipher, &ptls_openssl_aes128ecb, &ptls_openssl_sha256,
                                                           ptls_iovec_init(secret, sizeof(secret)));
    ptls_openssl_random_bytes(secret, sizeof(secret));
    token_aead = ptls_aead_new(&ptls_openssl_aes128gcm, &ptls_openssl_sha256, 1, secret, "");
    qctx->generate_resumption_token = &resumption_token_generator;
    ptls_clear_memory(secret, sizeof(secret));
    h2o_http3_server_amend_quicly_context(globalconf, qctx);

    /* TCP: HTTP/2 over TLS (ALPN h2 only) */
    int tcp_fd = open_tcp_listener(opts->host, opts->port);
    h2o_socket_t *tcp_sock = h2o_evloop_socket_create(ctx->loop, tcp_fd, H2O_SOCKET_FLAG_DONT_READ);
    h2o_socket_read_start(tcp_sock, on_tcp_accept);
    bench_log("listening on https://%s:%u (TCP: HTTP/2)", opts->host, opts->port);

    /* UDP: HTTP/3 */
    h2o_http3_server_ctx_t *h3ctx = h2o_mem_alloc(sizeof(*h3ctx));
    memset(h3ctx, 0, sizeof(*h3ctx));
    int udp_fd = open_udp_listener(opts->host, opts->port);
    h2o_socket_t *udp_sock = h2o_evloop_socket_create(ctx->loop, udp_fd, H2O_SOCKET_FLAG_DONT_READ);
    h2o_http3_server_init_context(ctx, &h3ctx->super, ctx->loop, udp_sock, NULL, qctx, &ctx->http3.next_cid, on_quic_accept, NULL,
                                  globalconf->http3.use_gso);
    h3ctx->accept_ctx = &accept_ctx;
    h3ctx->send_retry = 0;
    h3ctx->qpack.encoder_table_capacity = 4096;
    bench_log("listening on https://%s:%u (UDP: HTTP/3)", opts->host, opts->port);

    if (opts->stats_socket != NULL)
        start_stats_listener(ctx, opts->stats_socket);
}
