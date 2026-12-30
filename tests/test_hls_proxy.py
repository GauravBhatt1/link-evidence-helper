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
        self.assertIn("referer=https%3A%2F%2Fplayer.example%2F", rewritten)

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

    def test_web_app_embeds_play_stream_and_player_modal(self):
        self.assertIn("openStreamPlayer", web_app.HTML)
        self.assertIn('id="hlsModal"', web_app.HTML)
        self.assertIn('id="hlsAudioSel"', web_app.HTML)
        self.assertIn('id="hlsSubFile"', web_app.HTML)
        self.assertIn("Open in VLC", web_app.HTML)
        self.assertIn("Open in MX Player", web_app.HTML)
        self.assertIn("play-stream", web_app.HTML)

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
