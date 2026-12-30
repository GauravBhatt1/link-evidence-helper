"""Lightweight, SSRF-safe HLS proxy for web_app.py.

Supports disguised HLS VOD playlists (e.g. .html/.jpg/.css/.js/.png URLs
returning #EXTM3U content), forwards sanitized Referer/Origin/User-Agent/Range
headers, rewrites playlist segment and tag URIs back through /api/proxy/hls,
and streams media segments directly with CORS headers.
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

HLS_PROXY_PATH = "/api/proxy/hls"
MAX_HLS_PLAYLIST_BYTES = 8 * 1024 * 1024
MAX_PROXY_REDIRECTS = 5
STREAM_CHUNK_BYTES = 64 * 1024
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)

_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_SAFE_PASSTHROUGH_HEADERS = (
    "content-length",
    "content-range",
    "accept-ranges",
    "etag",
    "last-modified",
    "cache-control",
)


class ProxyValidationError(ValueError):
    """Raised when a proxy target URL fails safety validation."""


def is_unsafe_proxy_ip(raw_ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw_ip.strip().split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
    ):
        return True
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return False


def _sanitize_header_value(value: str, max_len: int = 1024) -> str:
    cleaned = str(value or "").replace("\r", "").replace("\n", "").strip()
    return cleaned[:max_len]


def _sanitize_http_origin_url(raw: str) -> str:
    cleaned = _sanitize_header_value(raw, 2048)
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    if parsed.username or parsed.password:
        return ""
    return cleaned


def _derive_origin(referer: str, explicit_origin: str) -> str:
    origin_url = _sanitize_http_origin_url(explicit_origin)
    if origin_url:
        parsed = urlparse(origin_url)
        return f"{parsed.scheme}://{parsed.netloc}"
    ref_url = _sanitize_http_origin_url(referer)
    if ref_url:
        parsed = urlparse(ref_url)
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def validate_proxy_target_url(raw_url: str, resolver=socket.getaddrinfo) -> tuple[Any, list[str]]:
    cleaned = _sanitize_header_value(raw_url, 4096)
    if not cleaned:
        raise ProxyValidationError("Missing stream URL.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ProxyValidationError("The requested stream URL is not allowed.")
    if parsed.username or parsed.password or parsed.fragment:
        raise ProxyValidationError("The requested stream URL is not allowed.")
    hostname = parsed.hostname.strip().lower()
    if hostname == "localhost" or hostname.endswith(".localhost") or hostname.endswith(".local"):
        raise ProxyValidationError("The requested stream URL is not allowed.")

    # Direct IP literal check before DNS lookup.
    try:
        ipaddress.ip_address(hostname.split("%", 1)[0])
        if is_unsafe_proxy_ip(hostname):
            raise ProxyValidationError("The requested stream URL is not allowed.")
        return parsed, [hostname]
    except ValueError:
        pass

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = resolver(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ProxyValidationError("The requested stream host could not be resolved.") from exc
    if not infos:
        raise ProxyValidationError("The requested stream host could not be resolved.")

    safe_ips: list[str] = []
    for info in infos:
        ip_str = str(info[4][0])
        if is_unsafe_proxy_ip(ip_str):
            raise ProxyValidationError("The requested stream URL is not allowed.")
        if ip_str not in safe_ips:
            safe_ips.append(ip_str)
    if not safe_ips:
        raise ProxyValidationError("The requested stream URL is not allowed.")
    return parsed, safe_ips


def is_hls_manifest_bytes(sample: bytes) -> bool:
    if not sample:
        return False
    text = sample.lstrip(b"\xef\xbb\xbf").lstrip()
    return text.startswith(b"#EXTM3U")


def build_proxied_uri(
    target_url: str,
    referer: str = "",
    origin: str = "",
    proxy_path: str = HLS_PROXY_PATH,
) -> str:
    params: list[tuple[str, str]] = [("url", target_url)]
    if referer:
        params.append(("referer", referer))
    if origin:
        params.append(("origin", origin))
    return f"{proxy_path}?{urlencode(params)}"


def rewrite_hls_playlist(
    body: str,
    base_url: str,
    referer: str = "",
    origin: str = "",
    proxy_path: str = HLS_PROXY_PATH,
) -> str:
    def _wrap(raw_uri: str) -> str:
        candidate = raw_uri.strip()
        if not candidate:
            return raw_uri
        if candidate.startswith(f"{proxy_path}?"):
            return candidate
        resolved = urljoin(base_url, candidate)
        parsed = urlparse(resolved)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return raw_uri
        return build_proxied_uri(resolved, referer=referer, origin=origin, proxy_path=proxy_path)

    out_lines: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            out_lines.append(line)
        elif stripped.startswith("#"):
            out_lines.append(_URI_ATTR_RE.sub(lambda m: f'URI="{_wrap(m.group(1))}"', line))
        else:
            out_lines.append(_wrap(stripped))
    return "\n".join(out_lines) + ("\n" if body.endswith("\n") else "")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, pinned_ip: str, timeout: float) -> None:
        super().__init__(host=host, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, pinned_ip: str, timeout: float) -> None:
        super().__init__(host=host, port=port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)


def _open_pinned_upstream(
    url: str,
    headers: dict[str, str],
    timeout: float = 20.0,
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, str]:
    current_url = url
    for _ in range(MAX_PROXY_REDIRECTS + 1):
        parsed, safe_ips = validate_proxy_target_url(current_url)
        hostname = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        pinned_ip = safe_ips[0]
        conn: http.client.HTTPConnection
        if parsed.scheme == "https":
            conn = _PinnedHTTPSConnection(hostname, port, pinned_ip, timeout=timeout)
        else:
            conn = _PinnedHTTPConnection(hostname, port, pinned_ip, timeout=timeout)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
        except Exception:
            conn.close()
            raise
        if resp.status in {301, 302, 303, 307, 308}:
            location = resp.getheader("Location")
            resp.read(4096)
            conn.close()
            if not location:
                raise ProxyValidationError("Upstream redirect did not include a destination.")
            current_url = urljoin(current_url, location)
            continue
        return conn, resp, current_url
    raise ProxyValidationError("Upstream redirected too many times.")


def _set_cors_headers(handler: Any) -> None:
    handler.send_header("access-control-allow-origin", "*")
    handler.send_header("access-control-allow-methods", "GET, OPTIONS")
    handler.send_header("access-control-allow-headers", "Range, Origin, Accept, Content-Type")
    handler.send_header("access-control-expose-headers", "Content-Length, Content-Range, Accept-Ranges")


def _send_proxy_error(handler: Any, status: HTTPStatus, code: str, message: str) -> None:
    import json

    raw = json.dumps({"ok": False, "success": False, "code": code, "error": message}).encode("utf-8")
    handler.send_response(status)
    _set_cors_headers(handler)
    handler.send_header("content-type", "application/json; charset=utf-8")
    handler.send_header("cache-control", "no-store")
    handler.send_header("content-length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def handle_hls_proxy_options(handler: Any) -> None:
    handler.send_response(HTTPStatus.NO_CONTENT)
    _set_cors_headers(handler)
    handler.send_header("cache-control", "public, max-age=86400")
    handler.end_headers()


def handle_hls_proxy_get(handler: Any, parsed: Any) -> None:
    params = parse_qs(parsed.query)
    raw_url = params.get("url", [""])[0]
    raw_referer = _sanitize_http_origin_url(params.get("referer", [""])[0])
    raw_origin = _derive_origin(raw_referer, params.get("origin", [""])[0])

    try:
        validate_proxy_target_url(raw_url)
    except ProxyValidationError as exc:
        _send_proxy_error(handler, HTTPStatus.BAD_REQUEST, "unsafe_url", str(exc))
        return

    req_headers: dict[str, str] = {
        "User-Agent": _sanitize_header_value(handler.headers.get("User-Agent") or DEFAULT_USER_AGENT, 512),
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }
    if raw_referer:
        req_headers["Referer"] = raw_referer
    if raw_origin:
        req_headers["Origin"] = raw_origin
    for passthrough in ("Range", "If-Range"):
        val = _sanitize_header_value(handler.headers.get(passthrough) or "", 256)
        if val:
            req_headers[passthrough] = val

    conn: http.client.HTTPConnection | None = None
    try:
        conn, upstream, final_url = _open_pinned_upstream(raw_url, req_headers)
        prefix = upstream.read(64)
        if is_hls_manifest_bytes(prefix):
            remainder = upstream.read(MAX_HLS_PLAYLIST_BYTES - len(prefix) + 1)
            full_bytes = prefix + remainder
            if len(full_bytes) > MAX_HLS_PLAYLIST_BYTES:
                _send_proxy_error(handler, HTTPStatus.BAD_GATEWAY, "playlist_too_large", "HLS playlist exceeded limit.")
                return
            decoded = full_bytes.decode("utf-8", errors="replace")
            rewritten = rewrite_hls_playlist(
                decoded,
                base_url=final_url,
                referer=raw_referer,
                origin=raw_origin,
                proxy_path=HLS_PROXY_PATH,
            ).encode("utf-8")
            handler.send_response(HTTPStatus.OK if upstream.status == 200 else upstream.status)
            _set_cors_headers(handler)
            handler.send_header("content-type", "application/vnd.apple.mpegurl")
            handler.send_header("cache-control", "no-store")
            handler.send_header("content-length", str(len(rewritten)))
            handler.end_headers()
            handler.wfile.write(rewritten)
            return

        # Media segment or direct video stream pass-through.
        handler.send_response(upstream.status)
        _set_cors_headers(handler)
        upstream_ct = upstream.getheader("Content-Type") or "application/octet-stream"
        handler.send_header("content-type", upstream_ct)
        for name in _SAFE_PASSTHROUGH_HEADERS:
            val = upstream.getheader(name)
            if val:
                handler.send_header(name, val)
        if not upstream.getheader("cache-control"):
            handler.send_header("cache-control", "public, max-age=3600")
        handler.end_headers()
        if prefix:
            handler.wfile.write(prefix)
        while True:
            chunk = upstream.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            handler.wfile.write(chunk)
    except ProxyValidationError as exc:
        _send_proxy_error(handler, HTTPStatus.BAD_REQUEST, "unsafe_url", str(exc))
    except (BrokenPipeError, ConnectionResetError):
        return
    except Exception:
        try:
            _send_proxy_error(handler, HTTPStatus.BAD_GATEWAY, "upstream_error", "Could not fetch the requested stream.")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
