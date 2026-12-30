import unittest
from unittest.mock import patch

import evidence_link_finder


class SafeRequestUrlTests(unittest.TestCase):
    def test_encodes_spaces_and_preserves_existing_escapes(self) -> None:
        raw = (
            "https://cdn.example/token/Movie (2026) Hindi 1080p [Tag].mkv"
            "?bytes=12345&name=already%20encoded"
        )
        encoded = evidence_link_finder.safe_request_url(raw)
        self.assertNotIn(" ", encoded)
        self.assertIn("Movie%20(2026)%20Hindi%201080p%20%5BTag%5D.mkv", encoded)
        self.assertIn("bytes=12345", encoded)
        self.assertIn("already%20encoded", encoded)

    def test_request_headers_and_fetch_html_use_encoded_url(self) -> None:
        raw = "https://cdn.example/path with spaces/file.mkv?bytes=1"
        captured_urls: list[str] = []

        class FakeResponse:
            status = 200
            headers = type("Headers", (), {"get": lambda *_: None, "get_content_charset": lambda *_: "utf-8"})()

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, *_):
                return b"<html>ok</html>"

        class FakeOpener:
            def open(self, req, timeout=None):
                captured_urls.append(req.full_url)
                return FakeResponse()

        with patch.object(evidence_link_finder, "build_opener", return_value=FakeOpener()):
            evidence_link_finder.request_headers(raw, method="HEAD", timeout=5)
            evidence_link_finder.fetch_html(raw, max_bytes=1024, timeout=5)

        self.assertEqual(len(captured_urls), 2)
        for url in captured_urls:
            self.assertNotIn(" ", url)
            self.assertIn("path%20with%20spaces/file.mkv?bytes=1", url)


if __name__ == "__main__":
    unittest.main()
