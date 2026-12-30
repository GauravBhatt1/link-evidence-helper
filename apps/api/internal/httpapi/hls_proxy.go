package httpapi

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"regexp"
	"strings"
	"time"
)

const (
	hlsProxyPath           = "/api/proxy/hls"
	maxHLSPlaylistBytes    = 8 << 20 // 8 MiB safety cap for buffering playlists
	maxHLSProxyRedirects   = 5
	hlsProxyHeaderPeekSize = 64
	hlsDefaultUserAgent    = "Mozilla/5.0 (compatible; LinkEvidenceHLSProxy/1.0)"
)

var (
	errUnsafeProxyURL = errors.New("unsafe upstream URL")
	hlsTagURIPattern  = regexp.MustCompile(`URI="([^"]+)"`)
	utf8BOM           = []byte{0xEF, 0xBB, 0xBF}
)

type hlsProxy struct {
	client       *http.Client
	allowPrivate bool
	timeout      time.Duration
}

func newHLSProxy() *hlsProxy {
	proxy := &hlsProxy{timeout: 30 * time.Second}
	dialer := &net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}
	transport := &http.Transport{
		Proxy:                 nil, // Never bypass SSRF controls via ambient HTTP_PROXY.
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          32,
		IdleConnTimeout:       60 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ExpectContinueTimeout: 1 * time.Second,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			return proxy.safeDialContext(ctx, dialer, network, addr)
		},
	}
	proxy.client = &http.Client{
		Transport: transport,
		Timeout:   proxy.timeout,
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if len(via) >= maxHLSProxyRedirects {
				return errors.New("too many redirects")
			}
			_, err := validateProxyTargetURL(req.URL.String(), proxy.allowPrivate)
			return err
		},
	}
	return proxy
}

func (p *hlsProxy) safeDialContext(ctx context.Context, dialer *net.Dialer, network, addr string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return nil, errUnsafeProxyURL
	}
	if !p.allowPrivate {
		ips, err := net.DefaultResolver.LookupNetIP(ctx, "ip", host)
		if err != nil || len(ips) == 0 {
			return nil, errUnsafeProxyURL
		}
		for _, ip := range ips {
			if isUnsafeProxyIP(ip) {
				return nil, errUnsafeProxyURL
			}
		}
		return dialer.DialContext(ctx, network, net.JoinHostPort(ips[0].String(), port))
	}
	return dialer.DialContext(ctx, network, addr)
}

func (api *apiHandler) hlsProxyHandler(writer http.ResponseWriter, request *http.Request) {
	setHLSProxyCORSHeaders(writer.Header())
	if request.Method == http.MethodOptions {
		writer.WriteHeader(http.StatusNoContent)
		return
	}
	requestID := api.requestID()
	writer.Header().Set("X-Request-ID", requestID)
	if request.Method != http.MethodGet {
		methodNotAllowed(writer, "GET, OPTIONS")
		return
	}

	proxy := api.proxy
	if proxy == nil {
		proxy = newHLSProxy()
	}

	query := request.URL.Query()
	rawTarget := strings.TrimSpace(query.Get("url"))
	if rawTarget == "" {
		writeError(writer, http.StatusBadRequest, "invalid_request", "Provide a url query parameter.", requestID)
		return
	}
	targetURL, err := validateProxyTargetURL(rawTarget, proxy.allowPrivate)
	if err != nil {
		writeError(writer, http.StatusBadRequest, "unsafe_url", "The requested stream URL is not allowed.", requestID)
		return
	}

	rawReferer := strings.TrimSpace(query.Get("referer"))
	var refererURL *url.URL
	if rawReferer != "" {
		refererURL, err = validateHeaderURL(rawReferer)
		if err != nil {
			writeError(writer, http.StatusBadRequest, "invalid_request", "Invalid referer parameter.", requestID)
			return
		}
	}
	rawOrigin := strings.TrimSpace(query.Get("origin"))
	var originValue string
	if rawOrigin != "" {
		originURL, originErr := validateHeaderURL(rawOrigin)
		if originErr != nil {
			writeError(writer, http.StatusBadRequest, "invalid_request", "Invalid origin parameter.", requestID)
			return
		}
		originValue = originURL.Scheme + "://" + originURL.Host
	} else if refererURL != nil {
		originValue = refererURL.Scheme + "://" + refererURL.Host
	}

	if !proxy.allowPrivate {
		ips, lookupErr := net.DefaultResolver.LookupNetIP(request.Context(), "ip", targetURL.Hostname())
		if lookupErr != nil || len(ips) == 0 {
			writeError(writer, http.StatusBadGateway, "upstream_unreachable", "Stream host could not be resolved.", requestID)
			return
		}
		for _, ip := range ips {
			if isUnsafeProxyIP(ip) {
				writeError(writer, http.StatusBadRequest, "unsafe_url", "The requested stream URL is not allowed.", requestID)
				return
			}
		}
	}

	upstreamReq, err := http.NewRequestWithContext(request.Context(), http.MethodGet, targetURL.String(), nil)
	if err != nil {
		writeError(writer, http.StatusBadRequest, "invalid_request", "The stream request could not be built.", requestID)
		return
	}
	upstreamReq.Header.Set("Accept", "*/*")
	if ua := strings.TrimSpace(request.Header.Get("User-Agent")); ua != "" && !strings.ContainsAny(ua, "\r\n\x00") {
		upstreamReq.Header.Set("User-Agent", ua)
	} else {
		upstreamReq.Header.Set("User-Agent", hlsDefaultUserAgent)
	}
	if refererURL != nil {
		upstreamReq.Header.Set("Referer", refererURL.String())
	}
	if originValue != "" {
		upstreamReq.Header.Set("Origin", originValue)
	}
	if rangeHeader := strings.TrimSpace(request.Header.Get("Range")); rangeHeader != "" && !strings.ContainsAny(rangeHeader, "\r\n\x00") {
		upstreamReq.Header.Set("Range", rangeHeader)
	}
	if ifRange := strings.TrimSpace(request.Header.Get("If-Range")); ifRange != "" && !strings.ContainsAny(ifRange, "\r\n\x00") {
		upstreamReq.Header.Set("If-Range", ifRange)
	}

	upstreamResp, err := proxy.client.Do(upstreamReq)
	if err != nil {
		if errors.Is(err, context.Canceled) {
			return
		}
		if errors.Is(err, errUnsafeProxyURL) {
			writeError(writer, http.StatusBadRequest, "unsafe_url", "The upstream redirect target is not allowed.", requestID)
			return
		}
		writeError(writer, http.StatusBadGateway, "upstream_failed", "Failed to fetch upstream stream resource.", requestID)
		return
	}
	defer upstreamResp.Body.Close()

	// Peek leading bytes to detect disguised #EXTM3U playlists even when served
	// with .html, .jpg, .css, .js, .png extensions or misleading Content-Type headers.
	reader := bufio.NewReader(upstreamResp.Body)
	peek, _ := reader.Peek(hlsProxyHeaderPeekSize)
	if upstreamResp.StatusCode >= 200 && upstreamResp.StatusCode < 300 && isHLSPlaylistPrefix(peek) {
		body, readErr := io.ReadAll(io.LimitReader(reader, maxHLSPlaylistBytes+1))
		if readErr != nil {
			writeError(writer, http.StatusBadGateway, "upstream_failed", "Failed to read HLS playlist.", requestID)
			return
		}
		if len(body) > maxHLSPlaylistBytes {
			writeError(writer, http.StatusBadGateway, "playlist_too_large", "HLS playlist exceeds proxy limit.", requestID)
			return
		}
		refererStr := ""
		if refererURL != nil {
			refererStr = refererURL.String()
		}
		rewritten := rewriteHLSPlaylist(string(body), upstreamResp.Request.URL, refererStr, originValue)
		writer.Header().Set("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
		writer.Header().Set("Cache-Control", "no-store")
		writer.Header().Set("Content-Length", fmt.Sprintf("%d", len(rewritten)))
		writer.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(writer, rewritten)
		return
	}

	// Stream media segments directly without buffering the entire payload.
	if ct := upstreamResp.Header.Get("Content-Type"); ct != "" {
		writer.Header().Set("Content-Type", ct)
	}
	if cl := upstreamResp.Header.Get("Content-Length"); cl != "" {
		writer.Header().Set("Content-Length", cl)
	}
	if cr := upstreamResp.Header.Get("Content-Range"); cr != "" {
		writer.Header().Set("Content-Range", cr)
	}
	if ar := upstreamResp.Header.Get("Accept-Ranges"); ar != "" {
		writer.Header().Set("Accept-Ranges", ar)
	} else {
		writer.Header().Set("Accept-Ranges", "bytes")
	}
	if etag := upstreamResp.Header.Get("ETag"); etag != "" {
		writer.Header().Set("ETag", etag)
	}
	if lm := upstreamResp.Header.Get("Last-Modified"); lm != "" {
		writer.Header().Set("Last-Modified", lm)
	}
	if cc := upstreamResp.Header.Get("Cache-Control"); cc != "" {
		writer.Header().Set("Cache-Control", cc)
	} else {
		writer.Header().Set("Cache-Control", "public, max-age=300")
	}
	writer.WriteHeader(upstreamResp.StatusCode)
	_, _ = io.Copy(writer, reader)
}

func setHLSProxyCORSHeaders(headers http.Header) {
	headers.Set("Access-Control-Allow-Origin", "*")
	headers.Set("Access-Control-Allow-Methods", "GET, OPTIONS")
	headers.Set("Access-Control-Allow-Headers", "Range, Origin, Accept, Content-Type")
	headers.Set("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")
}

func isHLSPlaylistPrefix(sample []byte) bool {
	trimmed := bytes.TrimPrefix(sample, utf8BOM)
	trimmed = bytes.TrimLeft(trimmed, " \t\r\n")
	return bytes.HasPrefix(trimmed, []byte("#EXTM3U"))
}

func rewriteHLSPlaylist(playlist string, baseURL *url.URL, referer, origin string) string {
	lines := strings.Split(playlist, "\n")
	out := make([]string, 0, len(lines))
	for _, rawLine := range lines {
		line := strings.TrimRight(rawLine, "\r")
		trimmed := strings.TrimSpace(line)
		if trimmed == "" {
			out = append(out, line)
			continue
		}
		if strings.HasPrefix(trimmed, "#") {
			rewrittenTag := hlsTagURIPattern.ReplaceAllStringFunc(line, func(match string) string {
				sub := hlsTagURIPattern.FindStringSubmatch(match)
				if len(sub) != 2 {
					return match
				}
				proxied := resolveAndProxyHLSURI(sub[1], baseURL, referer, origin)
				if proxied == "" {
					return match
				}
				return `URI="` + proxied + `"`
			})
			out = append(out, rewrittenTag)
			continue
		}
		proxied := resolveAndProxyHLSURI(trimmed, baseURL, referer, origin)
		if proxied == "" {
			out = append(out, line)
			continue
		}
		out = append(out, proxied)
	}
	return strings.Join(out, "\n")
}

func resolveAndProxyHLSURI(rawURI string, baseURL *url.URL, referer, origin string) string {
	ref, err := url.Parse(strings.TrimSpace(rawURI))
	if err != nil {
		return ""
	}
	resolved := baseURL.ResolveReference(ref)
	if (resolved.Scheme != "http" && resolved.Scheme != "https") || resolved.Host == "" || resolved.User != nil {
		return ""
	}
	params := url.Values{}
	params.Set("url", resolved.String())
	if referer != "" {
		params.Set("referer", referer)
	}
	if origin != "" {
		params.Set("origin", origin)
	}
	return hlsProxyPath + "?" + params.Encode()
}

func validateProxyTargetURL(raw string, allowPrivate bool) (*url.URL, error) {
	if strings.ContainsAny(raw, "\r\n\x00") {
		return nil, errUnsafeProxyURL
	}
	parsed, err := url.Parse(raw)
	if err != nil {
		return nil, errUnsafeProxyURL
	}
	if (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" || parsed.User != nil {
		return nil, errUnsafeProxyURL
	}
	host := strings.ToLower(strings.TrimSuffix(parsed.Hostname(), "."))
	if host == "" || (!allowPrivate && (host == "localhost" || strings.HasSuffix(host, ".localhost"))) {
		return nil, errUnsafeProxyURL
	}
	if port := parsed.Port(); port != "" && !allowPrivate {
		if (parsed.Scheme == "http" && port != "80") || (parsed.Scheme == "https" && port != "443") {
			return nil, errUnsafeProxyURL
		}
	}
	if addr, parseErr := netip.ParseAddr(host); parseErr == nil && !allowPrivate {
		if isUnsafeProxyIP(addr) {
			return nil, errUnsafeProxyURL
		}
	}
	return parsed, nil
}

func validateHeaderURL(raw string) (*url.URL, error) {
	if strings.ContainsAny(raw, "\r\n\x00") {
		return nil, errUnsafeProxyURL
	}
	parsed, err := url.Parse(raw)
	if err != nil {
		return nil, errUnsafeProxyURL
	}
	if (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" || parsed.User != nil {
		return nil, errUnsafeProxyURL
	}
	return parsed, nil
}

func isUnsafeProxyIP(addr netip.Addr) bool {
	addr = addr.Unmap()
	if !addr.IsValid() ||
		addr.IsLoopback() ||
		addr.IsPrivate() ||
		addr.IsMulticast() ||
		addr.IsUnspecified() ||
		addr.IsLinkLocalUnicast() ||
		addr.IsLinkLocalMulticast() {
		return true
	}
	if addr.Is4() {
		b := addr.As4()
		if b[0] == 0 ||
			(b[0] == 100 && b[1] >= 64 && b[1] <= 127) ||
			(b[0] == 192 && b[1] == 0 && b[2] == 0) ||
			(b[0] == 192 && b[1] == 0 && b[2] == 2) ||
			(b[0] == 198 && (b[1] == 18 || b[1] == 19)) ||
			(b[0] == 198 && b[1] == 51 && b[2] == 100) ||
			(b[0] == 203 && b[1] == 0 && b[2] == 113) {
			return true
		}
	}
	if addr.Is6() {
		docPrefix := netip.MustParsePrefix("2001:db8::/32")
		if docPrefix.Contains(addr) {
			return true
		}
	}
	return false
}
