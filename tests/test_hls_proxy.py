import io
import json
import unittest
from http import HTTPStatus
from urllib.parse import urlparse

import hls_proxy
import web_app


class _FakeHandler:
    def __init__(self, headers=None):
        self.headers = headers or {}
        self.status = None
        self.response_headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key.lower()] = value

    def end_headers(self):
        pass


class HlsProxyTests(unittest.TestCase):
    def test_blocks_private_loopback_and_cgnat_ips(self):
        for bad in (
            "127.0.0.1",
            "10.0.0.5",
            "172.16.0.1",
            "192.168.1.10",
            "169.254.169.254",
            "100.64.0.1",
            "::1",
            "::ffff:127.0.0.1",
        ):
            self.assertTrue(hls_proxy.is_unsafe_proxy_ip(bad), bad)
        self.assertFalse(hls_proxy.is_unsafe_proxy_ip("93.184.216.34"))

    def test_validate_rejects_local_and_unsafe_urls(self):
        for url in (
            "",
            "file:///etc/passwd",
            "http://127.0.0.1:8765/health",
            "http://localhost/test",
            "https://user:pass@cdn.example/master.html",
            "https://cdn.example/master.html#frag",
        ):
            with self.assertRaises(hls_proxy.ProxyValidationError, msg=url):
                hls_proxy.validate_proxy_target_url(url)

    def test_detects_disguised_extm3u_with_optional_bom(self):
        self.assertTrue(hls_proxy.is_hls_manifest_bytes(b"\xef\xbb\xbf  #EXTM3U\n#EXT-X-VERSION:3"))
        self.assertTrue(hls_proxy.is_hls_manifest_bytes(b"#EXTM3U\n"))
        self.assertFalse(hls_proxy.is_hls_manifest_bytes(b"<!doctype html><html>"))

    def test_rewrites_relative_and_tag_uris_through_proxy(self):
        playlist = (
            "#EXTM3U\n"
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Hindi",URI="audio/hi.html"\n'
            "#EXTINF:4.0,\n"
            "/range/seg_01.jpg\n"
            "#EXTINF:4.0,\n"
            "seg_02.css\n"
            "https://other.example/seg_03.js\n"
            "seg_04.png\n"
        )
        rewritten = hls_proxy.rewrite_hls_playlist(
            playlist,
            base_url="https://cdn.example/range/master.html",
            referer="https://player.example/",
            origin="https://player.example",
        )
        self.assertIn('URI="/api/proxy/hls?url=https%3A%2F%2Fcdn.example%2Frange%2Faudio%2Fhi.html', rewritten)
        self.assertIn("/api/proxy/hls?url=https%3A%2F%2Fcdn.example%2Frange%2Fseg_01.jpg", rewritten)
        self.assertIn("/api/proxy/hls?url=https%3A%2F%2Fcdn.example%2Frange%2Fseg_02.css", rewritten)
        self.assertIn("/api/proxy/hls?url=https%3A%2F%2Fother.example%2Fseg_03.js", rewritten)
        self.assertIn("/api/proxy/hls?url=https%3A%2F%2Fcdn.example%2Frange%2Fseg_04.png", rewritten)
        self.assertIn("referer=https%3A%2F%2Fplayer.example%2F", rewritten)
        self.assertIn("origin=https%3A%2F%2Fplayer.example", rewritten)

    def test_options_and_ssrf_error_responses(self):
        opt = _FakeHandler()
        hls_proxy.handle_hls_proxy_options(opt)
        self.assertEqual(opt.status, HTTPStatus.NO_CONTENT)
        self.assertEqual(opt.response_headers.get("access-control-allow-origin"), "*")

        bad = _FakeHandler()
        hls_proxy.handle_hls_proxy_get(bad, urlparse("/api/proxy/hls?url=http%3A%2F%2F127.0.0.1%3A8080%2Fx"))
        self.assertEqual(bad.status, HTTPStatus.BAD_REQUEST)
        payload = json.loads(bad.wfile.getvalue().decode("utf-8"))
        self.assertEqual(payload["code"], "unsafe_url")

    def test_live_proxy_forwards_referer_origin_and_range_and_rewrites_disguised_playlist(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from unittest.mock import patch
        from urllib.parse import quote

        seen_requests = []
        seg_bytes = b"0123456789abcdef"

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                seen_requests.append((self.path, dict(self.headers)))
                if self.path == "/range/master.html":
                    body = b"#EXTM3U\n#EXTINF:4.0,\nseg_01.png\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/range/seg_01.png":
                    rng = self.headers.get("Range")
                    if rng == "bytes=0-9":
                        chunk = seg_bytes[:10]
                        self.send_response(206)
                        self.send_header("Content-Type", "image/png")
                        self.send_header("Content-Range", f"bytes 0-9/{len(seg_bytes)}")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(seg_bytes)))
                    self.end_headers()
                    self.wfile.write(seg_bytes)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def allow_local(raw_url):
                return urlparse(raw_url), ["127.0.0.1"]

            with patch.object(hls_proxy, "validate_proxy_target_url", side_effect=allow_local):
                pl_handler = _FakeHandler()
                pl_query = (
                    f"/api/proxy/hls?url={quote(f'http://127.0.0.1:{port}/range/master.html', safe='')}"
                    f"&referer={quote('https://player.example/watch/1', safe='')}"
                )
                hls_proxy.handle_hls_proxy_get(pl_handler, urlparse(pl_query))
                self.assertEqual(pl_handler.status, 200)
                self.assertEqual(pl_handler.response_headers.get("content-type"), "application/vnd.apple.mpegurl")
                rewritten = pl_handler.wfile.getvalue().decode("utf-8")
                self.assertIn(f"seg_01.png", rewritten)
                self.assertIn("/api/proxy/hls?url=", rewritten)

                seg_handler = _FakeHandler(headers={"Range": "bytes=0-9"})
                seg_query = (
                    f"/api/proxy/hls?url={quote(f'http://127.0.0.1:{port}/range/seg_01.png', safe='')}"
                    f"&referer={quote('https://player.example/watch/1', safe='')}"
                    f"&origin={quote('https://player.example', safe='')}"
                )
                hls_proxy.handle_hls_proxy_get(seg_handler, urlparse(seg_query))
                self.assertEqual(seg_handler.status, 206)
                self.assertEqual(seg_handler.wfile.getvalue(), seg_bytes[:10])
                self.assertEqual(seg_handler.response_headers.get("content-range"), f"bytes 0-9/{len(seg_bytes)}")
                self.assertEqual(seg_handler.response_headers.get("access-control-allow-origin"), "*")

            self.assertEqual(len(seen_requests), 2)
            self.assertEqual(seen_requests[0][1].get("Referer"), "https://player.example/watch/1")
            self.assertEqual(seen_requests[0][1].get("Origin"), "https://player.example")
            self.assertEqual(seen_requests[1][1].get("Range"), "bytes=0-9")
            self.assertEqual(seen_requests[1][1].get("Origin"), "https://player.example")
        finally:
            server.shutdown()
            server.server_close()

    def test_web_app_embeds_play_stream_and_player_modal(self):
        self.assertIn("openStreamPlayer(url, title, referer, origin)", web_app.HTML)
        self.assertIn('data-referer="${escapeHtml(item.referer || "")}"', web_app.HTML)
        self.assertIn('data-origin="${escapeHtml(item.origin || "")}"', web_app.HTML)
        self.assertIn('id="hlsModal"', web_app.HTML)
        self.assertIn('id="hlsAudioSel"', web_app.HTML)
        self.assertIn('id="hlsSubFile"', web_app.HTML)
        self.assertIn("Open in VLC", web_app.HTML)
        self.assertIn("Open in MX Player", web_app.HTML)
        self.assertIn("play-stream", web_app.HTML)

    def test_enrich_delivery_link_and_captured_manifests_sanitization(self):
        enriched = web_app.enrich_delivery_link({
            "url": "https://cdn.example/range/master.html",
            "page_url": "https://player.example/watch/42",
            "quality": "1080p",
            "size": "1.5 GB",
        })
        self.assertEqual(enriched["referer"], "https://player.example/watch/42")
        self.assertEqual(enriched["origin"], "https://player.example")

        explicit = web_app.enrich_delivery_link({
            "url": "https://cdn.example/range/master.html",
            "referer": "https://embed.example/p/9",
            "origin": "https://embed.example/extra",
            "page_url": "https://ignored.example/",
        })
        self.assertEqual(explicit["referer"], "https://embed.example/p/9")
        self.assertEqual(explicit["origin"], "https://embed.example")

        cleaned = web_app.sanitize_captured_manifests([
            {
                "url": "https://cdn.example/range/master.html",
                "status": 200,
                "contentType": "text/html",
                "headers": {
                    "referer": "https://player.example/watch/42",
                    "origin": "https://player.example",
                    "userAgent": "TestAgent/1.0",
                },
                "capturedAt": "2026-12-30T10:00:00Z",
            },
            {
                "url": "https://cdn.example/range/missing.html",
                "status": 404,
                "contentType": "text/html",
                "headers": {},
                "capturedAt": "2026-12-30T10:00:00Z",
            },
        ])
        self.assertEqual(len(cleaned), 1)
        self.assertEqual(cleaned[0]["headers"]["referer"], "https://player.example/watch/42")
        self.assertEqual(cleaned[0]["headers"]["origin"], "https://player.example")

    def test_app_handler_serves_root_health_and_hls_proxy(self):
        from http.server import HTTPServer
        import threading
        import urllib.error
        import urllib.request

        server = HTTPServer(("127.0.0.1", 0), web_app.AppHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode())["ok"])

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                html_body = resp.read().decode("utf-8")
                self.assertIn("hlsModal", html_body)

            opt_req = urllib.request.Request(f"http://127.0.0.1:{port}/api/proxy/hls", method="OPTIONS")
            with urllib.request.urlopen(opt_req, timeout=5) as resp:
                self.assertEqual(resp.status, 204)
                self.assertEqual(resp.headers.get("access-control-allow-origin"), "*")

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/proxy/hls?url=http://127.0.0.1:8080/x", timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            self.assertEqual(json.loads(ctx.exception.read().decode())["code"], "unsafe_url")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
