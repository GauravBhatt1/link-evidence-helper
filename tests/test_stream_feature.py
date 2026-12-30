import io
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

import stream_adapter
import web_app


class _FakeHandler:
    def __init__(self):
        self.status = None
        self.response_headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key.lower()] = value

    def end_headers(self):
        pass


class StreamFeatureTests(unittest.TestCase):
    def test_parse_hdplay4u_search_results_deduplicates_and_resolves_posters(self):
        sample_html = """
        <html><body>
          <header><a href="/home">Ignore Header</a></header>
          <main>
            <article>
              <a href="/movie/alpha-2026/">
                <img data-src="/img/alpha.jpg" alt="Alpha">
                Alpha (2026)
              </a>
            </article>
            <article>
              <a href="/movie/alpha-2026/">Alpha (2026)</a>
            </article>
            <article>
              <a href="https://external.example/skip/">External Link</a>
            </article>
          </main>
        </body></html>
        """
        results = stream_adapter.parse_hdplay4u_search_results(sample_html, "https://hdplay4u.net/")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Alpha (2026)")
        self.assertEqual(results[0]["url"], "https://hdplay4u.net/movie/alpha-2026/")
        self.assertEqual(results[0]["poster"], "https://hdplay4u.net/img/alpha.jpg")
        self.assertEqual(results[0]["year"], "2026")

    def test_parse_hdplay4u_search_json(self):
        payload = {
            "ok": True,
            "items": [
                {
                    "title": "Ikka",
                    "watch": "/watch/tt39632269",
                    "year": "2026",
                    "media_type": "movie",
                    "quality": "1080p",
                    "langs": ["HI", "TA", "TE"],
                    "poster_sm": "https://image.tmdb.org/t/p/w342/sample.jpg",
                },
                {
                    "title": "Ikka",
                    "watch": "/watch/tt39632269",
                },
            ],
        }
        results = stream_adapter.parse_hdplay4u_search_json(payload, "https://hdplay4u.net")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://hdplay4u.net/watch/tt39632269")
        self.assertEqual(results[0]["quality"], "1080p")
        self.assertEqual(results[0]["languages"], "HI, TA, TE")
        self.assertEqual(results[0]["poster"], "https://image.tmdb.org/t/p/w342/sample.jpg")

    def test_ffmpeg_remux_command_and_safe_filename(self):
        cmd = stream_adapter.build_ffmpeg_remux_command(
            "https://cdn.example/range/master.html",
            referer="https://hdplay4u.net/",
            origin="https://hdplay4u.net",
            user_agent="StreamTest/1.0",
            ffmpeg_bin="/usr/bin/ffmpeg",
        )
        self.assertEqual(cmd[0], "/usr/bin/ffmpeg")
        self.assertIn("-allowed_extensions", cmd)
        self.assertEqual(cmd[cmd.index("-allowed_extensions") + 1], "ALL")
        self.assertEqual(cmd[cmd.index("-c") + 1], "copy")
        whitelist = cmd[cmd.index("-protocol_whitelist") + 1]
        self.assertNotIn("file", whitelist.split(","))
        headers = cmd[cmd.index("-headers") + 1]
        self.assertIn("Referer: https://hdplay4u.net/\r\n", headers)
        self.assertIn("Origin: https://hdplay4u.net\r\n", headers)
        self.assertIn("User-Agent: StreamTest/1.0\r\n", headers)

        self.assertEqual(stream_adapter._safe_filename("../../Bad Name: 2026!"), "Bad_Name_2026.mp4")

    def test_ssrf_guards_block_local_urls(self):
        with self.assertRaises(stream_adapter.StreamAdapterError) as ctx:
            stream_adapter.search_hdplay4u("Alpha", base_url="http://127.0.0.1:8765")
        self.assertEqual(ctx.exception.code, "unsafe_url")

        with self.assertRaises(stream_adapter.StreamAdapterError) as ctx:
            stream_adapter.capture_stream_manifest("http://127.0.0.1:8080/master.html")
        self.assertEqual(ctx.exception.code, "unsafe_url")

        fake = _FakeHandler()
        stream_adapter.stream_mp4_remux(fake, "http://127.0.0.1:8080/master.html")
        self.assertEqual(fake.status, 400)
        self.assertEqual(json.loads(fake.wfile.getvalue().decode())["code"], "unsafe_url")

    def test_playwright_intercepts_disguised_html_extm3u_manifest(self):
        class MockStreamServer(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/watch/demo":
                    page = (
                        b"<!doctype html><html><body><script>"
                        b"fetch('/range/master.html').catch(()=>{});"
                        b"</script></body></html>"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    self.wfile.write(page)
                    return
                if self.path == "/range/master.html":
                    manifest = b"#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:4.0,\nseg_01.jpg\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(manifest)))
                    self.end_headers()
                    self.wfile.write(manifest)
                    return
                self.send_response(404)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), MockStreamServer)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = stream_adapter.capture_stream_manifest(
                f"http://127.0.0.1:{port}/watch/demo",
                referer="https://hdplay4u.net/",
                origin="https://hdplay4u.net",
                user_agent="StreamTestAgent/1.0",
                timeout_ms=10_000,
                settle_ms=3_000,
                allow_private_for_test=True,
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["mode"], "playwright-intercept")
            self.assertEqual(result["manifest_url"], f"http://127.0.0.1:{port}/range/master.html")
            self.assertEqual(result["referer"], "https://hdplay4u.net/")
            self.assertEqual(result["origin"], "https://hdplay4u.net")
            self.assertEqual(result["user_agent"], "StreamTestAgent/1.0")
        finally:
            server.shutdown()
            server.server_close()

    def test_web_app_stream_routes_and_nav_link(self):
        server = HTTPServer(("127.0.0.1", 0), web_app.AppHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                index_html = resp.read().decode("utf-8")
                self.assertIn('href="/stream"', index_html)
                self.assertIn('id="homeBtn"', index_html)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/stream", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                stream_html = resp.read().decode("utf-8")
                self.assertIn("#0a0a0c", stream_html)
                self.assertIn("hdplay4u.net", stream_html)
                self.assertIn("hlsInstance.audioTracks", stream_html)
                self.assertIn("Download MP4", stream_html)
                self.assertIn("/api/proxy/hls", stream_html)
                self.assertIn('id="fallbackActions"', stream_html)
                self.assertIn('id="openSourceBtn"', stream_html)
                self.assertIn('id="switchPasteBtn"', stream_html)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stream/search", timeout=5)
            self.assertEqual(ctx.exception.code, 400)

            capture_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/stream/capture",
                data=json.dumps({"url": "http://127.0.0.1:8080/x"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(capture_req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stream/download?url=http://127.0.0.1:8080/x", timeout=5)
            self.assertEqual(ctx.exception.code, 400)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
