// ksd_gql_bridge: 本地 GQL TLS 桥接器。
// Kasada Client-Integrity 票绑定签发时的 TLS 指纹；Go 生产链用 tls-client
// profiles.Firefox_147 签票，而 DropSentry 的 reqwest 默认 TLS 指纹不同，
// 导致 ViewerDropsDashboard 报 IntegrityCheckFailed。
// 本桥接器以与签名器完全一致的 TLS profile 转发 Rust 侧 GQL 请求，
// 使挂机复用的 1-B 票能通过校验。监听 127.0.0.1，不对外暴露。
package main

import (
	"bytes"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	fhttp "github.com/bogdanfinn/fhttp"
	tls_client "github.com/bogdanfinn/tls-client"
	"github.com/bogdanfinn/tls-client/profiles"
)

const defaultHost = "gql.twitch.tv"

var allowedHosts = map[string]bool{
	"gql.twitch.tv":   true,
	"k.twitchcdn.net": true,
}

var (
	proxyURL string
	debugLog bool
	clientPool sync.Pool
	reqSem     = make(chan struct{}, 64)
	nReq      atomic.Int64
	nErr      atomic.Int64
)

func newClient() (tls_client.HttpClient, error) {
	opts := []tls_client.HttpClientOption{
		tls_client.WithClientProfile(profiles.Firefox_147),
		tls_client.WithTimeoutSeconds(60),
		tls_client.WithRandomTLSExtensionOrder(),
	}
	if proxyURL != "" {
		opts = append(opts, tls_client.WithProxyUrl(proxyURL))
	}
	return tls_client.NewHttpClient(tls_client.NewNoopLogger(), opts...)
}

func hopByHop(k string) bool {
	switch strings.ToLower(k) {
	case "host", "connection", "proxy-connection", "keep-alive",
		"transfer-encoding", "upgrade", "content-length", "accept-encoding",
		"content-encoding", "x-bridge-host":
		return true
	}
	return false
}

func proxyHandler(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/health" {
		_, _ = w.Write([]byte(fmt.Sprintf("OK req=%d err=%d\n", nReq.Load(), nErr.Load())))
		return
	}
	ci, _ := clientPool.Get().(tls_client.HttpClient)
	if ci == nil {
		var err error
		ci, err = newClient()
		if err != nil {
			nErr.Add(1)
			http.Error(w, "client_init: "+err.Error(), 502)
			return
		}
	}
	defer clientPool.Put(ci)
	reqSem <- struct{}{}
	defer func() { <-reqSem }()
	nReq.Add(1)

	host := r.Header.Get("X-Bridge-Host")
	if host == "" {
		host = defaultHost
	}
	if !allowedHosts[host] {
		nErr.Add(1)
		http.Error(w, "host_not_allowed: "+host, 400)
		return
	}
	var reqBody []byte
	if r.Body != nil {
		var berr error
		reqBody, berr = io.ReadAll(r.Body)
		if berr != nil {
			nErr.Add(1)
			http.Error(w, "read body: "+berr.Error(), 400)
			return
		}
	}
	var (
		resp *fhttp.Response
		body []byte
		err  error
	)
	// 上游/代理偶发抖动时重试一次（GQL 查询与领取均幂等），避免把单次 502 抛给挂机
	for attempt := 0; attempt < 2; attempt++ {
		var req *fhttp.Request
		req, err = fhttp.NewRequest(r.Method, "https://"+host+r.URL.RequestURI(), bytes.NewReader(reqBody))
		if err != nil {
			nErr.Add(1)
			http.Error(w, "req_build: "+err.Error(), 400)
			return
		}
		for k, vals := range r.Header {
			if hopByHop(k) {
				continue
			}
			for _, v := range vals {
				req.Header.Add(k, v)
			}
		}
		resp, err = ci.Do(req)
		if err != nil {
			if attempt == 0 {
				time.Sleep(200 * time.Millisecond)
				continue
			}
			break
		}
		body, err = io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if err != nil {
			if attempt == 0 {
				time.Sleep(200 * time.Millisecond)
				continue
			}
			break
		}
		if resp.StatusCode >= 500 && attempt == 0 {
			time.Sleep(250 * time.Millisecond)
			continue
		}
		err = nil
		break
	}
	if err != nil {
		nErr.Add(1)
		fmt.Fprintf(os.Stderr, "[bridge] %s EXC %v\n", time.Now().Format("15:04:05"), err)
		http.Error(w, "upstream: "+err.Error(), 502)
		return
	}
	for k, vals := range resp.Header {
		if hopByHop(k) {
			continue
		}
		for _, v := range vals {
			w.Header().Add(k, v)
		}
	}
	if debugLog {
		auth := r.Header.Get("Authorization")
		if len(auth) > 16 {
			auth = auth[len(auth)-10:]
		}
		nullCamp := strings.Contains(string(body), `"dropCampaigns":null`)
		if nullCamp || nReq.Load() <= 20 {
			fmt.Fprintf(os.Stderr, "[bridge] #%d %s auth=%s ci=%d ct=%d sid=%s host=%s status=%d nullCamp=%v body=%.120s\n",
				nReq.Load(), time.Now().Format("15:04:05"), auth,
				len(r.Header.Get("Client-Integrity")), len(r.Header.Get("x-kpsdk-ct")),
				r.Header.Get("client-session-id"), host, resp.StatusCode, nullCamp, string(body))
		}
	}
	w.WriteHeader(resp.StatusCode)
	_, _ = w.Write(body)
}

func main() {
	addr := flag.String("addr", "127.0.0.1:18765", "listen address")
	px := flag.String("proxy", "http://127.0.0.1:7897", "upstream proxy")
	dbg := flag.Bool("debug", false, "log request/response diagnostics")
	flag.Parse()
	proxyURL = *px
	debugLog = *dbg
	clientPool.New = func() any {
		c, err := newClient()
		if err != nil {
			fmt.Fprintf(os.Stderr, "[bridge] client init failed: %v\n", err)
			return nil
		}
		return c
	}
	ln, err := net.Listen("tcp", *addr)
	if err != nil {
		fmt.Fprintf(os.Stderr, "[bridge] listen %s: %v\n", *addr, err)
		os.Exit(1)
	}
	s := &http.Server{Handler: http.HandlerFunc(proxyHandler), ReadHeaderTimeout: 15 * time.Second}
	fmt.Printf("[bridge] listening %s -> Twitch (gql.twitch.tv,k.twitchcdn.net) via %s profile=Firefox_147\n", *addr, proxyURL)
	os.Stdout.Sync()
	if err := s.Serve(ln); err != nil {
		fmt.Fprintf(os.Stderr, "[bridge] serve: %v\n", err)
		os.Exit(1)
	}
}
