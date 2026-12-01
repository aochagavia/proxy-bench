#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#include <openssl/err.h>
#include <openssl/pem.h>
#include <openssl/ssl.h>
#include "picotls.h"
#include "picotls/openssl.h"
#if BENCH_USE_FUSION
#include "picotls/fusion.h"
#endif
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

const char *bench_peer_addr(h2o_conn_t *conn, char *buf, size_t bufsz)
{
    struct sockaddr_storage ss;
    socklen_t sslen;
    char host[NI_MAXHOST];

    if ((sslen = conn->callbacks->get_peername(conn, (void *)&ss)) == 0 ||
        h2o_socket_getnumerichost((void *)&ss, sslen, host) == SIZE_MAX) {
        snprintf(buf, bufsz, "?");
        return buf;
    }
    int32_t port = h2o_socket_getport((void *)&ss);
    if (ss.ss_family == AF_INET6) {
        snprintf(buf, bufsz, "[%s]:%d", host, (int)port);
    } else {
        snprintf(buf, bufsz, "%s:%d", host, (int)port);
    }
    return buf;
}

double bench_ms_since(struct timeval since)
{
    struct timeval now;
    gettimeofday(&now, NULL);
    return (now.tv_sec - since.tv_sec) * 1000.0 + (now.tv_usec - since.tv_usec) / 1000.0;
}

static void on_terminate(int signo)
{
    /* async-signal-safe exit; nothing to flush as logging uses write(2) */
    static const char msg[] = "terminating\n";
    (void)!write(STDOUT_FILENO, msg, sizeof(msg) - 1);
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

void bench_print_listen_usage(const bench_listen_opts_t *opts)
{
    fprintf(stderr, "  --listen HOST:PORT   address to listen on, TCP (HTTP/2) and UDP (HTTP/3); may be repeated.\n"
                    "                       IPv6 addresses must be bracketed. Default: %s:%u\n"
                    "  --cert FILE          PEM certificate\n"
                    "  --key FILE           PEM private key\n"
                    "  --cpu N              pin the process to CPU N (default: don't pin)\n"
                    "  --no-h3              do not listen for HTTP/3\n"
                    "  --quic-initial-udp-payload N\n"
                    "                       size of the QUIC packets to send, unless the client's Initial packets are larger\n"
                    "                       (1200-1472, default: %u). quicly does no path MTU discovery, so this is final.\n"
                    "                       quic-go clients drop packets above 1452 bytes\n",
            opts->default_host, opts->default_port, opts->initial_udp_payload != 0 ? opts->initial_udp_payload : 1280);
}

static void parse_hostport(const char *arg, const char **host, unsigned short *port)
{
    const char *colon = strrchr(arg, ':');
    if (colon == NULL)
        fatal("invalid --listen value (expected HOST:PORT): %s", arg);
    size_t hostlen = colon - arg;
    char *h = strndup(arg, hostlen);
    /* strip brackets around IPv6 literals */
    if (hostlen >= 2 && h[0] == '[' && h[hostlen - 1] == ']') {
        h[hostlen - 1] = '\0';
        memmove(h, h + 1, hostlen - 1);
    }
    *host = h;
    long p = strtol(colon + 1, NULL, 10);
    if (p <= 0 || p > 65535)
        fatal("invalid port in --listen: %s", arg);
    *port = (unsigned short)p;
}

int bench_parse_listen_opt(bench_listen_opts_t *opts, int argc, char **argv, int *i)
{
    const char *arg = argv[*i];
#define TAKE_ARG()                                                                                                                 \
    ({                                                                                                                             \
        if (*i + 1 >= argc)                                                                                                        \
            fatal("option %s requires an argument", arg);                                                                          \
        argv[++*i];                                                                                                                \
    })
    if (strcmp(arg, "--listen") == 0) {
        if (opts->num_listen == BENCH_MAX_LISTEN)
            fatal("too many --listen options");
        parse_hostport(TAKE_ARG(), &opts->listen[opts->num_listen].host, &opts->listen[opts->num_listen].port);
        ++opts->num_listen;
    } else if (strcmp(arg, "--cert") == 0) {
        opts->cert_file = TAKE_ARG();
    } else if (strcmp(arg, "--key") == 0) {
        opts->key_file = TAKE_ARG();
    } else if (strcmp(arg, "--cpu") == 0) {
        opts->cpu = atoi(TAKE_ARG());
    } else if (strcmp(arg, "--no-h3") == 0) {
        opts->enable_h3 = 0;
    } else if (strcmp(arg, "--quic-initial-udp-payload") == 0) {
        const char *v = TAKE_ARG();
        long n = strtol(v, NULL, 10);
        /* the upper bound is what fits h2o's send buffers (1500 bytes per packet, see h2o_http3_send) */
        if (n < 1200 || n > 1472)
            fatal("invalid --quic-initial-udp-payload (expected 1200-1472): %s", v);
        opts->initial_udp_payload = (unsigned)n;
    } else {
        return 0;
    }
    return 1;
#undef TAKE_ARG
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

#if BENCH_USE_FUSION
    /* AES-GCM via fusion is significantly faster than OpenSSL for QUIC packet protection; this is what h2o's standalone server uses
     * as well */
    if (ptls_fusion_is_supported_by_cpu() && getenv("BENCH_NO_FUSION") == NULL) {
        static ptls_cipher_suite_t aes128 = {PTLS_CIPHER_SUITE_AES_128_GCM_SHA256, &ptls_fusion_aes128gcm, &ptls_openssl_sha256,
                                             PTLS_CIPHER_SUITE_NAME_AES_128_GCM_SHA256},
                                   aes256 = {PTLS_CIPHER_SUITE_AES_256_GCM_SHA384, &ptls_fusion_aes256gcm, &ptls_openssl_sha384,
                                             PTLS_CIPHER_SUITE_NAME_AES_256_GCM_SHA384};
        cipher_suites[0] = &aes128;
        cipher_suites[1] = &aes256;
        cipher_suites[2] = &ptls_openssl_chacha20poly1305sha256;
        cipher_suites[3] = NULL;
    } else
#endif
    {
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
              errno == EADDRNOTAVAIL ? " (the default addresses are set up by netsim/netsim.py apply)" : "");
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

static h2o_quic_conn_t *on_quic_accept(h2o_quic_ctx_t *_ctx, quicly_address_t *destaddr, quicly_address_t *srcaddr,
                                       quicly_decoded_packet_t *packet)
{
    h2o_http3_server_ctx_t *ctx = (void *)_ctx;
    h2o_http3_conn_t *conn = h2o_http3_server_accept(ctx, destaddr, srcaddr, packet, NULL, &H2O_HTTP3_CONN_CALLBACKS);
    if (conn == NULL || conn == &h2o_http3_accept_conn_closed)
        return NULL;
    return &conn->super; /* may be &h2o_quic_accept_conn_decryption_failed, which the caller handles */
}

void bench_start_listeners(h2o_context_t *ctx, h2o_globalconf_t *globalconf, const bench_listen_opts_t *_opts)
{
    bench_listen_opts_t opts = *_opts;
    if (opts.cert_file == NULL || opts.key_file == NULL)
        fatal("--cert and --key are required");
    if (opts.num_listen == 0) {
        opts.listen[0].host = opts.default_host;
        opts.listen[0].port = opts.default_port;
        opts.num_listen = 1;
    }

    accept_ctx.ctx = ctx;
    accept_ctx.hosts = globalconf->hosts;
    accept_ctx.ssl_ctx = setup_openssl(&opts);

    /* QUIC context, shared by all UDP listeners */
    quicly_context_t *qctx = NULL;
    if (opts.enable_h3) {
        qctx = h2o_mem_alloc(sizeof(*qctx));
        *qctx = quicly_spec_context;
        if (opts.initial_udp_payload != 0)
            qctx->initial_egress_max_udp_payload_size = (uint16_t)opts.initial_udp_payload;
        /* Pace packets, rather than sending each congestion window as a burst when an ACK opens it. Without pacing, a
         * 50 ms RTT path gives line-rate bursts and long silences, the bursts overflow the receive side at the end of slow
         * start, and Reno spends the rest of the transfer growing back one packet per RTT (direct HTTP/3 downloads went
         * from ~250 to ~800 Mbit/s with pacing). Congestion control stays quicly's default, Reno. egress[0] is the only
         * egress profile in use (alt_egress_ratio is all zeros). */
        qctx->egress[0].pacing = 1;
        qctx->tls = setup_picotls(&opts);
        uint8_t secret[PTLS_SHA256_DIGEST_SIZE];
        ptls_openssl_random_bytes(secret, sizeof(secret));
        ptls_cipher_algorithm_t *cid_cipher = &ptls_openssl_quiclb;
#if BENCH_USE_FUSION
        if (ptls_fusion_is_supported_by_cpu())
            cid_cipher = &ptls_fusion_quiclb;
#endif
        qctx->cid_encryptor = quicly_new_default_cid_encryptor(cid_cipher, &ptls_openssl_aes128ecb, &ptls_openssl_sha256,
                                                               ptls_iovec_init(secret, sizeof(secret)));
        ptls_openssl_random_bytes(secret, sizeof(secret));
        token_aead = ptls_aead_new(&ptls_openssl_aes128gcm, &ptls_openssl_sha256, 1, secret, "");
        qctx->generate_resumption_token = &resumption_token_generator;
        ptls_clear_memory(secret, sizeof(secret));
        h2o_http3_server_amend_quicly_context(globalconf, qctx);
    }

    for (size_t i = 0; i != opts.num_listen; ++i) {
        const char *host = opts.listen[i].host;
        unsigned short port = opts.listen[i].port;
        int v6 = strchr(host, ':') != NULL;

        /* TCP: HTTP/2 over TLS (ALPN h2 only) */
        int tcp_fd = open_tcp_listener(host, port);
        h2o_socket_t *tcp_sock = h2o_evloop_socket_create(ctx->loop, tcp_fd, H2O_SOCKET_FLAG_DONT_READ);
        h2o_socket_read_start(tcp_sock, on_tcp_accept);
        bench_log("listening on https://%s%s%s:%u (TCP: HTTP/2)", v6 ? "[" : "", host, v6 ? "]" : "", port);

        /* UDP: HTTP/3 */
        if (qctx != NULL) {
            h2o_http3_server_ctx_t *h3ctx = h2o_mem_alloc(sizeof(*h3ctx));
            memset(h3ctx, 0, sizeof(*h3ctx));
            int udp_fd = open_udp_listener(host, port);
            h2o_socket_t *udp_sock = h2o_evloop_socket_create(ctx->loop, udp_fd, H2O_SOCKET_FLAG_DONT_READ);
            int use_gso = globalconf->http3.use_gso && getenv("BENCH_NO_GSO") == NULL;
            h2o_http3_server_init_context(ctx, &h3ctx->super, ctx->loop, udp_sock, NULL, qctx, &ctx->http3.next_cid,
                                          on_quic_accept, NULL, use_gso);
            h3ctx->accept_ctx = &accept_ctx;
            h3ctx->send_retry = 0;
            h3ctx->qpack.encoder_table_capacity = 4096;
            bench_log("listening on https://%s%s%s:%u (UDP: HTTP/3)", v6 ? "[" : "", host, v6 ? "]" : "", port);
        }
    }
}
