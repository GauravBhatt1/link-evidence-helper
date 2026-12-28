import unittest
from unittest.mock import patch

import movie_report_finder
import web_app


class TvFindLinksTests(unittest.TestCase):
    def test_find_listing_links_matches_fastdlserver_fxlinks_and_gdflix(self):
        html = """
        <html><body>
          <h3>Season 1 | 720p [250MB/E]</h3>
          <a href="https://dl.fastdlserver.site/file/abc123">Download 720p FastDL</a>
          <a href="https://fxlinks.sbs/elinks/dex999/">Download 720p FXLinks</a>
          <a href="https://gdflix.dad/file/xyz789">Download 720p GDFlix</a>
        </body></html>
        """
        with patch.object(movie_report_finder, "fetch_html", return_value=html):
            links = movie_report_finder.find_listing_links(
                "https://source.example/show-season-1", "720p", 5, 100_000
            )
        hrefs = [link.href for link in links]
        self.assertIn("https://dl.fastdlserver.site/file/abc123", hrefs)
        self.assertIn("https://fxlinks.sbs/elinks/dex999/", hrefs)
        self.assertIn("https://gdflix.dad/file/xyz789", hrefs)

    def test_is_fxlinks_url_accepts_rotated_domains(self):
        self.assertTrue(web_app.is_fxlinks_url("https://fxlinks.rest/elinks/abc/"))
        self.assertTrue(web_app.is_fxlinks_url("https://fxlinks.sbs/elinks/abc/"))
        self.assertTrue(web_app.is_fxlinks_url("https://fxlinks.pro/elinks/abc/"))
        self.assertFalse(web_app.is_fxlinks_url("https://example.com/other/abc/"))

    def test_resolve_inner_link_resolves_fxlinks_urls(self):
        direct = "https://video-downloads.googleusercontent.com/episode-01.mkv"
        with patch.object(
            web_app,
            "fxlinks_inner_options",
            return_value=[{"url": direct, "listing": "https://dl.fastdlserver.site/x", "label": "E01"}],
        ) as fx_mock:
            resolved = web_app.resolve_inner_link("https://fxlinks.sbs/elinks/abc/")
        self.assertEqual(resolved, direct)
        fx_mock.assert_called_once()

    def test_resolve_request_uses_card_quality_instead_of_hardcoded_default(self):
        self.assertIn("button.dataset.quality || chosenVariantQuality() || state.quality", web_app.HTML)
        self.assertIn('data-quality="${escapeHtml(qualityLabel)}"', web_app.HTML)


if __name__ == "__main__":
    unittest.main()
