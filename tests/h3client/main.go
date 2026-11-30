// h3client is an HTTP/3 test client for the speed test server, optionally tunneling through a CONNECT-UDP (RFC 9298) proxy.
//
// Without -proxy, it talks HTTP/3 to the origin directly. With -proxy, it opens an HTTP/3 connection to the proxy, establishes a
// CONNECT-UDP tunnel to the origin and runs a second QUIC connection (HTTP/3 to the origin) inside it. UDP payloads travel either
// as HTTP Datagrams (default; via masque-go) or, with -capsules, as DATAGRAM capsules on the request stream (with HTTP Datagrams
// disabled on the proxy connection). connect-proxy does not support capsules and refuses such tunnels; -capsules exists to test
// that refusal (and to try other proxies).
//
// By default it runs a sequence of requests modeled after the @cloudflare/speedtest client (latency probes with bytes=0,
// downloads and uploads of increasing size). Use -get/-post for single requests.
package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"runtime/pprof"
	"strings"
	"sync"
	"time"

	"github.com/quic-go/masque-go"
	"github.com/quic-go/quic-go"
	"github.com/quic-go/quic-go/http3"
	"github.com/quic-go/quic-go/quicvarint"
	"github.com/yosida95/uritemplate/v3"
)

var (
	originURL   = flag.String("origin", "https://198.18.2.2:8443", "speed test server base URL")
	originCA    = flag.String("cacert", "server/certs/speedtest-server.crt", "certificate (or CA) to trust for the origin")
	proxyURL    = flag.String("proxy", "", "CONNECT-UDP proxy base URL, e.g. https://198.18.1.2:4433 (empty: connect directly)")
	proxyCA     = flag.String("proxy-cacert", "server/certs/connect-proxy.crt", "certificate (or CA) to trust for the proxy")
	useCapsules = flag.Bool("capsules", false, "carry UDP payloads in DATAGRAM capsules instead of HTTP Datagrams")
	rawDgrams   = flag.Bool("raw-datagrams", false, "use HTTP Datagrams without masque-go (sends the CONNECT-UDP request without "+
		"waiting, so it can reach the proxy before the client's SETTINGS)")
	getBytes    = flag.Int64("get", -1, "only do a single GET /__down?bytes=N")
	postBytes   = flag.Int64("post", -1, "only do a single POST /__up?bytes=N")
	quick       = flag.Bool("quick", false, "run a shorter speed test sequence")
	cpuProfile  = flag.String("cpuprofile", "", "write a Go CPU profile to this file")
	proxyPkt    = flag.Int("proxy-initial-packet-size", 1350, "size of the Initial packets sent to the -proxy, which a quicly "+
		"proxy adopts as its packet size if above 1280 (Firefox sends ~1252)")
	smallPkts   = flag.Bool("small-packets", false, "use 1200-byte packets without PMTUD even without -proxy (as done through a proxy)")
)

func loadPool(path string) *x509.CertPool {
	pem, err := os.ReadFile(path)
	if err != nil {
		log.Fatalf("reading %s: %v", path, err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(pem) {
		log.Fatalf("no certificates in %s", path)
	}
	return pool
}

func main() {
	flag.Parse()
	log.SetFlags(log.Ltime | log.Lmicroseconds)
	if *cpuProfile != "" {
		f, err := os.Create(*cpuProfile)
		if err != nil {
			log.Fatal(err)
		}
		pprof.StartCPUProfile(f)
		defer pprof.StopCPUProfile()
	}

	origin, err := url.Parse(*originURL)
	if err != nil {
		log.Fatal(err)
	}
	originTLS := &tls.Config{RootCAs: loadPool(*originCA), NextProtos: []string{http3.NextProtoH3}}

	// how the HTTP/3 connection to the origin reaches it
	var dial func(ctx context.Context, addr string, tlsConf *tls.Config, conf *quic.Config) (*quic.Conn, error)
	var cleanup func()
	if *proxyURL == "" {
		log.Printf("connecting to %s directly over HTTP/3", origin.Host)
		dial = quic.DialAddrEarly
		cleanup = func() {}
	} else {
		pconn, closeTunnel := openTunnel(origin)
		dial = func(ctx context.Context, addr string, tlsConf *tls.Config, conf *quic.Config) (*quic.Conn, error) {
			// the tunnel is connected to the origin; the address passed here is only informative
			return quic.Dial(ctx, pconn, pconn.(interface{ RemoteAddr() net.Addr }).RemoteAddr(), tlsConf, conf)
		}
		cleanup = closeTunnel
	}

	tr := &http3.Transport{
		TLSClientConfig: originTLS,
		// keep packets small enough to fit into a proxied datagram (proxy path MTU minus QUIC/H3 overhead)
		QUICConfig: &quic.Config{InitialPacketSize: 1200, DisablePathMTUDiscovery: *proxyURL != "" || *smallPkts},
		Dial:       dial,
	}
	client := &http.Client{Transport: tr}

	ok := true
	switch {
	case *getBytes >= 0:
		ok = download(client, origin, *getBytes, nil) == nil
	case *postBytes >= 0:
		ok = upload(client, origin, *postBytes) == nil
	default:
		ok = runSpeedTest(client, origin)
	}
	tr.Close()
	cleanup()
	pprof.StopCPUProfile()
	if !ok {
		os.Exit(1)
	}
}

// ---------------------------------------------------------------------------------------------------------------------------
// requests

func endpoint(origin *url.URL, path string, bytes int64, extra string) string {
	u := *origin
	u.Path = path
	u.RawQuery = fmt.Sprintf("bytes=%d%s", bytes, extra)
	return u.String()
}

func describe(rsp *http.Response) string {
	return fmt.Sprintf("%s %d server-timing=%q", rsp.Proto, rsp.StatusCode, rsp.Header.Get("Server-Timing"))
}

func download(client *http.Client, origin *url.URL, n int64, latency *time.Duration) error {
	start := time.Now()
	rsp, err := client.Get(endpoint(origin, "/__down", n, "&measId=h3client"))
	if err != nil {
		log.Printf("GET /__down?bytes=%d: %v", n, err)
		return err
	}
	ttfb := time.Since(start)
	got, err := io.Copy(io.Discard, rsp.Body)
	rsp.Body.Close()
	elapsed := time.Since(start)
	if err == nil && (rsp.StatusCode != 200 || got != n) {
		err = fmt.Errorf("unexpected response: status %d, %d bytes", rsp.StatusCode, got)
	}
	if err != nil {
		log.Printf("GET /__down?bytes=%d: %v", n, err)
		return err
	}
	if latency != nil {
		*latency = ttfb
		return nil
	}
	log.Printf("GET  /__down?bytes=%-10d %s ttfb=%v total=%v %.1f Mbit/s", n, describe(rsp), ttfb.Round(time.Microsecond),
		elapsed.Round(time.Microsecond), float64(got)*8/elapsed.Seconds()/1e6)
	return nil
}

func upload(client *http.Client, origin *url.URL, n int64) error {
	body := bytes.Repeat([]byte{'0'}, int(n))
	start := time.Now()
	rsp, err := client.Post(endpoint(origin, "/__up", n, "&measId=h3client"), "text/plain;charset=UTF-8", bytes.NewReader(body))
	if err != nil {
		log.Printf("POST /__up?bytes=%d: %v", n, err)
		return err
	}
	io.Copy(io.Discard, rsp.Body)
	rsp.Body.Close()
	elapsed := time.Since(start)
	if rsp.StatusCode != 200 {
		log.Printf("POST /__up?bytes=%d: status %d", n, rsp.StatusCode)
		return errors.New("bad status")
	}
	log.Printf("POST /__up?bytes=%-11d %s total=%v %.1f Mbit/s", n, describe(rsp), elapsed.Round(time.Microsecond),
		float64(n)*8/elapsed.Seconds()/1e6)
	return nil
}

// runSpeedTest mimics the measurement sequence of @cloudflare/speedtest's default configuration (abridged with -quick).
func runSpeedTest(client *http.Client, origin *url.URL) bool {
	type step struct {
		kind  string
		bytes int64
		count int
	}
	steps := []step{
		{"latency", 0, 20},
		{"down", 1e5, 10}, {"down", 1e6, 8}, {"up", 1e5, 8}, {"up", 1e6, 6},
		{"down", 1e7, 6}, {"up", 1e7, 4}, {"down", 25e6, 4}, {"up", 25e6, 4},
		{"down", 1e8, 3}, {"up", 5e7, 3}, {"down", 25e7, 2},
	}
	if *quick {
		steps = []step{{"latency", 0, 5}, {"down", 1e5, 2}, {"up", 1e5, 2}, {"down", 1e7, 2}, {"up", 1e7, 2}}
	}
	for _, s := range steps {
		var latencies []string
		for i := 0; i < s.count; i++ {
			var err error
			switch s.kind {
			case "latency":
				var d time.Duration
				if err = download(client, origin, 0, &d); err == nil {
					latencies = append(latencies, d.Round(time.Microsecond).String())
				}
			case "down":
				err = download(client, origin, s.bytes, nil)
			case "up":
				err = upload(client, origin, s.bytes)
			}
			if err != nil {
				return false
			}
		}
		if latencies != nil {
			log.Printf("latency (GET /__down?bytes=0, TTFB): %s", strings.Join(latencies, " "))
		}
	}
	log.Printf("speed test sequence completed")
	return true
}

// ---------------------------------------------------------------------------------------------------------------------------
// CONNECT-UDP tunnel

// openTunnel establishes a CONNECT-UDP tunnel through the proxy to the origin's UDP port. The returned PacketConn sends and
// receives the UDP payloads exchanged with the origin.
func openTunnel(origin *url.URL) (net.PacketConn, func()) {
	proxy, err := url.Parse(*proxyURL)
	if err != nil {
		log.Fatal(err)
	}
	template := uritemplate.MustNew(strings.TrimSuffix(proxy.String(), "/") +
		"/.well-known/masque/udp/{target_host}/{target_port}/")
	target := origin.Host
	if origin.Port() == "" {
		target = net.JoinHostPort(origin.Hostname(), "443")
	}
	proxyTLS := &tls.Config{RootCAs: loadPool(*proxyCA), NextProtos: []string{http3.NextProtoH3}}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	if !*useCapsules && !*rawDgrams {
		tr := &masque.Transport{
			TLSClientConfig: proxyTLS,
			QUICConfig:      &quic.Config{EnableDatagrams: true, InitialPacketSize: uint16(*proxyPkt)},
		}
		req, err := masque.NewRequest(ctx, template, target)
		if err != nil {
			log.Fatal(err)
		}
		conn, rsp, err := tr.Dial(req)
		if err != nil {
			log.Fatalf("CONNECT-UDP via %s failed: %v", proxy.Host, err)
		}
		log.Printf("CONNECT-UDP tunnel to %s via %s established (%s %d, proxy-status=%q), using HTTP Datagrams", target,
			proxy.Host, rsp.Proto, rsp.StatusCode, rsp.Header.Get("Proxy-Status"))
		return conn, func() { conn.Close() }
	}

	// Raw modes. Capsules: HTTP Datagrams disabled on the proxy connection (no SETTINGS_H3_DATAGRAM, no QUIC DATAGRAM frames).
	qconn, err := quic.DialAddr(ctx, proxy.Host, proxyTLS, &quic.Config{InitialPacketSize: uint16(*proxyPkt), EnableDatagrams: *rawDgrams})
	if err != nil {
		log.Fatalf("dialing proxy %s: %v", proxy.Host, err)
	}
	h3 := (&http3.Transport{EnableDatagrams: *rawDgrams}).NewClientConn(qconn)
	select {
	case <-h3.ReceivedSettings():
	case <-ctx.Done():
		log.Fatal("timeout waiting for the proxy's SETTINGS")
	}
	if !h3.Settings().EnableExtendedConnect {
		log.Fatal("proxy did not enable extended CONNECT")
	}
	rstr, err := h3.OpenRequestStream(ctx)
	if err != nil {
		log.Fatal(err)
	}
	expanded, err := template.Expand(uritemplate.Values{
		"target_host": uritemplate.String(origin.Hostname()),
		"target_port": uritemplate.String(origin.Port()),
	})
	if err != nil {
		log.Fatal(err)
	}
	u, err := url.Parse(expanded)
	if err != nil {
		log.Fatal(err)
	}
	req := &http.Request{Method: http.MethodConnect, URL: u, Proto: "connect-udp", Host: u.Host,
		Header: http.Header{http3.CapsuleProtocolHeader: []string{"?1"}}}
	req = req.WithContext(context.Background())
	if err := rstr.SendRequestHeader(req); err != nil {
		log.Fatal(err)
	}
	rsp, err := rstr.ReadResponse()
	if err != nil {
		log.Fatal(err)
	}
	if rsp.StatusCode/100 != 2 {
		log.Fatalf("CONNECT-UDP via %s failed: status %d", proxy.Host, rsp.StatusCode)
	}
	if *rawDgrams {
		log.Printf("CONNECT-UDP tunnel to %s via %s established (%s %d), using HTTP Datagrams (raw)", target, proxy.Host,
			rsp.Proto, rsp.StatusCode)
		pc := newDatagramConn(rstr, qconn.LocalAddr(), &net.UDPAddr{})
		return pc, func() {
			pc.Close()
			qconn.CloseWithError(0, "")
		}
	}
	log.Printf("CONNECT-UDP tunnel to %s via %s established (%s %d, proxy-status=%q), using DATAGRAM capsules", target,
		proxy.Host, rsp.Proto, rsp.StatusCode, rsp.Header.Get("Proxy-Status"))
	pc := newCapsuleConn(rstr, qconn.LocalAddr(), &net.UDPAddr{})
	return pc, func() {
		pc.Close()
		qconn.CloseWithError(0, "")
	}
}

// capsuleConn is a net.PacketConn carrying UDP payloads in RFC 9297 DATAGRAM capsules (type 0x00) with RFC 9298 Context ID 0.
type capsuleConn struct {
	str                *http3.RequestStream
	local, remote      net.Addr
	incoming           chan []byte
	closed             chan struct{}
	closeOnce          sync.Once
	writeMu            sync.Mutex
	readDeadline       time.Time
	readDeadlineMu     sync.Mutex
	readDeadlineChange chan struct{}
}

func newCapsuleConn(str *http3.RequestStream, local, remote net.Addr) *capsuleConn {
	c := &capsuleConn{str: str, local: local, remote: remote, incoming: make(chan []byte, 1024), closed: make(chan struct{}),
		readDeadlineChange: make(chan struct{}, 1)}
	go c.readLoop()
	return c
}

func (c *capsuleConn) readLoop() {
	parser := http3.NewCapsuleParser(c.str)
	for {
		ct, r, err := parser.Next()
		if err != nil {
			c.Close()
			return
		}
		payload, err := io.ReadAll(r)
		if err != nil {
			c.Close()
			return
		}
		if ct != 0 { // not a DATAGRAM capsule
			continue
		}
		ctxID, n, err := quicvarint.Parse(payload)
		if err != nil || ctxID != 0 {
			continue
		}
		select {
		case c.incoming <- payload[n:]:
		default: // drop, like a full UDP socket buffer would
		}
	}
}

func (c *capsuleConn) ReadFrom(b []byte) (int, net.Addr, error) {
	for {
		c.readDeadlineMu.Lock()
		deadline := c.readDeadline
		c.readDeadlineMu.Unlock()
		var timeout <-chan time.Time
		var timer *time.Timer
		if !deadline.IsZero() {
			timer = time.NewTimer(time.Until(deadline))
			timeout = timer.C
		}
		stop := func() {
			if timer != nil {
				timer.Stop()
			}
		}
		select {
		case p := <-c.incoming:
			stop()
			return copy(b, p), c.remote, nil
		case <-c.closed:
			stop()
			return 0, nil, net.ErrClosed
		case <-timeout:
			return 0, nil, os.ErrDeadlineExceeded
		case <-c.readDeadlineChange:
			stop()
		}
	}
}

func (c *capsuleConn) WriteTo(p []byte, _ net.Addr) (int, error) {
	value := make([]byte, 0, len(p)+1)
	value = quicvarint.Append(value, 0) // Context ID 0: UDP payload
	value = append(value, p...)
	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	if err := http3.WriteCapsule(quicvarint.NewWriter(c.str), 0, value); err != nil {
		return 0, err
	}
	return len(p), nil
}

func (c *capsuleConn) Close() error {
	c.closeOnce.Do(func() {
		close(c.closed)
		c.str.CancelRead(quic.StreamErrorCode(http3.ErrCodeNoError))
		c.str.Close()
	})
	return nil
}

func (c *capsuleConn) LocalAddr() net.Addr { return c.local }
func (c *capsuleConn) RemoteAddr() net.Addr { return c.remote }
func (c *capsuleConn) SetDeadline(t time.Time) error {
	c.SetReadDeadline(t)
	return nil
}
func (c *capsuleConn) SetReadDeadline(t time.Time) error {
	c.readDeadlineMu.Lock()
	c.readDeadline = t
	c.readDeadlineMu.Unlock()
	select {
	case c.readDeadlineChange <- struct{}{}:
	default:
	}
	return nil
}
func (c *capsuleConn) SetWriteDeadline(time.Time) error { return nil }

// datagramConn is a net.PacketConn carrying UDP payloads in HTTP Datagrams (RFC 9297) with RFC 9298 Context ID 0, implemented
// directly on an http3.RequestStream (i.e. without masque-go).
type datagramConn struct {
	*capsuleConn // reuses the queueing / deadline logic; the stream is only used for datagrams
}

func newDatagramConn(str *http3.RequestStream, local, remote net.Addr) *datagramConn {
	c := &capsuleConn{str: str, local: local, remote: remote, incoming: make(chan []byte, 1024), closed: make(chan struct{}),
		readDeadlineChange: make(chan struct{}, 1)}
	go func() {
		for {
			b, err := str.ReceiveDatagram(context.Background())
			if err != nil {
				c.Close()
				return
			}
			ctxID, n, err := quicvarint.Parse(b)
			if err != nil || ctxID != 0 {
				continue
			}
			select {
			case c.incoming <- b[n:]:
			default:
			}
		}
	}()
	return &datagramConn{c}
}

func (c *datagramConn) WriteTo(p []byte, _ net.Addr) (int, error) {
	b := make([]byte, 0, len(p)+1)
	b = quicvarint.Append(b, 0) // Context ID 0: UDP payload
	b = append(b, p...)
	if err := c.str.SendDatagram(b); err != nil {
		return 0, err
	}
	return len(p), nil
}
