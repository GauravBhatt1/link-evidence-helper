package httpapi

import (
	"io"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"strings"
	"testing"
)

func testHLSAPIHandler(allowPrivate bool) http.Handler {
	proxy := newHLSProxy()
	proxy.allowPrivate = allowPrivate
	api := &apiHandler{searcher: &stubSearcher{}, proxy: proxy}
	mux := http.NewServeMux()
	mux.HandleFunc(hlsProxyPath, api.hlsProxyHandler)
	return api.securityHeaders(mux)
}

func TestHLSProxyMethodBoundariesAndPreflight(t *testing.T) {
	handler := testHLSAPIHandler(false)

	preflight := httptest.NewRecorder()
	handler.ServeHTTP(preflight, httptest.NewRequest(http.MethodOptions, "/api/proxy/hls", nil))
	if preflight.Code != http.StatusNoContent {
		t.Fatalf("OPTIONS status = %d", preflight.Code)
	}
	if preflight.Header().Get("Access-Control-Allow-Origin") != "*" {
		t.Fatal("missing CORS allow-origin header on OPTIONS")
	}

	postRec := httptest.NewRecorder()
	handler.ServeHTTP(postRec, httptest.NewRequest(http.MethodPost, "/api/proxy/hls?url=https://streams.example/p.html", nil))
	if postRec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("POST status = %d", postRec.Code)
	}

	missingRec := httptest.NewRecorder()
	handler.ServeHTTP(missingRec, httptest.NewRequest(http.MethodGet, "/api/proxy/hls", nil))
	if missingRec.Code != http.StatusBadRequest {
		t.Fatalf("missing url status = %d", missingRec.Code)
	}
}

func TestHLSProxyRejectsSSRFTargets(t *testing.T) {
	for _, rawIP := range []string{
		"127.0.0.1",
		"10.0.0.1",
		"172.16.5.4",
		"192.168.1.1",
		"169.254.169.254",
		"100.64.0.1",
		"0.0.0.0",
		"192.0.2.10",
		"::1",
		"fc00::1",
		"fe80::1",
		"::ffff:127.0.0.1",
		"2001:db8::1",
	} {
		addr := netip.MustParseAddr(rawIP)
		if !isUnsafeProxyIP(addr) {
			t.Fatalf("expected IP %s to be blocked", rawIP)
		}
	}
	if isUnsafeProxyIP(netip.MustParseAddr("8.8.8.8")) {
		t.Fatal("public IPv4 8.8.8.8 should be allowed")
	}

	handler := testHLSAPIHandler(false)
	for _, badURL := range []string{
		"http://127.0.0.1/secret.m3u8",
		"http://localhost/secret.m3u8",
		"http://169.254.169.254/latest/meta-data/",
		"http://10.0.0.5/stream.html",
		"file:///etc/passwd",
		"https://user:pass@streams.example/playlist.html",
		"https://streams.example:8443/playlist.html",
	} {
		target := "/api/proxy/hls?url=" + url.QueryEscape(badURL)
		recorder := httptest.NewRecorder()
		handler.ServeHTTP(recorder, httptest.NewRequest(http.MethodGet, target, nil))
		if recorder.Code != http.StatusBadRequest {
			t.Fatalf("expected 400 for %q, got %d body=%s", badURL, recorder.Code, recorder.Body.String())
		}
	}
}

func TestRewriteHLSPlaylistRewritesFakeExtensionsAndTagURIs(t *testing.T) {
	base, err := url.Parse("https://cdn.example/range/master.html")
	if err != nil {
		t.Fatal(err)
	}
	playlist := strings.Join([]string{
		"#EXTM3U",
		"#EXT-X-VERSION:7",
		`#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Hindi",URI="audio/hi.html"`,
		`#EXT-X-MAP:URI="/range/init.png"`,
		`#EXT-X-KEY:METHOD=AES-128,URI="../keys/sample.js"`,
		"#EXTINF:6.0,",
		"/range/seg01.html",
		"#EXTINF:6.0,",
		"seg02.jpg",
		"#EXTINF:6.0,",
		"seg03.css?token=abc",
		"#EXTINF:6.0,",
		"https://alt.example/seg04.js",
		"#EXT-X-ENDLIST",
	}, "\n")

	referer := "https://player.example/watch/1"
	origin := "https://player.example"
	rewritten := rewriteHLSPlaylist(playlist, base, referer, origin)

	expectedTargets := []string{
		"https://cdn.example/range/audio/hi.html",
		"https://cdn.example/range/init.png",
		"https://cdn.example/keys/sample.js",
		"https://cdn.example/range/seg01.html",
		"https://cdn.example/range/seg02.jpg",
		"https://cdn.example/range/seg03.css?token=abc",
		"https://alt.example/seg04.js",
	}
	for _, want := range expectedTargets {
		encoded := url.QueryEscape(want)
		if !strings.Contains(rewritten, encoded) {
			t.Fatalf("rewritten playlist missing proxied target %q:\n%s", want, rewritten)
		}
	}
	if !strings.Contains(rewritten, "referer="+url.QueryEscape(referer)) {
		t.Fatalf("rewritten playlist missing referer forwarding:\n%s", rewritten)
	}
	if !strings.Contains(rewritten, "origin="+url.QueryEscape(origin)) {
		t.Fatalf("rewritten playlist missing origin forwarding:\n%s", rewritten)
	}
}

func TestHLSProxyForwardsHeadersRewritesPlaylistAndStreamsRange(t *testing.T) {
	var seenReferer, seenOrigin, seenRange string
	segmentBytes := []byte("0123456789abcdef-segment-data")

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenReferer = r.Header.Get("Referer")
		seenOrigin = r.Header.Get("Origin")
		seenRange = r.Header.Get("Range")
		switch r.URL.Path {
		case "/range/playlist.html":
			// Disguised playlist with wrong text/html Content-Type and UTF-8 BOM.
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			_, _ = w.Write([]byte("\xef\xbb\xbf#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:4.0,\nseg01.jpg\n#EXT-X-ENDLIST\n"))
		case "/range/seg01.jpg":
			w.Header().Set("Content-Type", "image/jpeg")
			w.Header().Set("Accept-Ranges", "bytes")
			w.Header().Set("Cache-Control", "public, max-age=3600")
			if r.Header.Get("Range") == "bytes=0-9" {
				w.Header().Set("Content-Range", "bytes 0-9/29")
				w.WriteHeader(http.StatusPartialContent)
				_, _ = w.Write(segmentBytes[:10])
				return
			}
			_, _ = w.Write(segmentBytes)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()

	handler := testHLSAPIHandler(true)

	// 1. Disguised playlist request
	plURL := "/api/proxy/hls?url=" + url.QueryEscape(upstream.URL+"/range/playlist.html") +
		"&referer=" + url.QueryEscape("https://player.example/embed/42")
	plRec := httptest.NewRecorder()
	handler.ServeHTTP(plRec, httptest.NewRequest(http.MethodGet, plURL, nil))
	if plRec.Code != http.StatusOK {
		t.Fatalf("playlist status = %d body=%s", plRec.Code, plRec.Body.String())
	}
	if !strings.HasPrefix(plRec.Header().Get("Content-Type"), "application/vnd.apple.mpegurl") {
		t.Fatalf("playlist content-type = %q", plRec.Header().Get("Content-Type"))
	}
	if plRec.Header().Get("Access-Control-Allow-Origin") != "*" {
		t.Fatal("playlist missing CORS header")
	}
	if seenReferer != "https://player.example/embed/42" {
		t.Fatalf("forwarded Referer = %q", seenReferer)
	}
	if seenOrigin != "https://player.example" {
		t.Fatalf("derived Origin = %q", seenOrigin)
	}
	wantSeg := url.QueryEscape(upstream.URL + "/range/seg01.jpg")
	if !strings.Contains(plRec.Body.String(), "/api/proxy/hls?") || !strings.Contains(plRec.Body.String(), wantSeg) {
		t.Fatalf("unexpected rewritten playlist:\n%s", plRec.Body.String())
	}

	// 2. Media segment Range request
	segURL := "/api/proxy/hls?url=" + wantSeg +
		"&referer=" + url.QueryEscape("https://player.example/embed/42")
	segReq := httptest.NewRequest(http.MethodGet, segURL, nil)
	segReq.Header.Set("Range", "bytes=0-9")
	segRec := httptest.NewRecorder()
	handler.ServeHTTP(segRec, segReq)
	if segRec.Code != http.StatusPartialContent {
		t.Fatalf("segment status = %d body=%s", segRec.Code, segRec.Body.String())
	}
	if seenRange != "bytes=0-9" {
		t.Fatalf("forwarded Range = %q", seenRange)
	}
	if segRec.Header().Get("Content-Range") != "bytes 0-9/29" {
		t.Fatalf("Content-Range = %q", segRec.Header().Get("Content-Range"))
	}
	if segRec.Header().Get("Cache-Control") != "public, max-age=3600" {
		t.Fatalf("Cache-Control pass-through = %q", segRec.Header().Get("Cache-Control"))
	}
	body, _ := io.ReadAll(segRec.Body)
	if string(body) != "0123456789" {
		t.Fatalf("segment body = %q", string(body))
	}
}
