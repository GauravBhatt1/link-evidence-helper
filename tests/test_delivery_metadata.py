import unittest

import web_app


class DeliveryMetadataTests(unittest.TestCase):
    def test_verified_response_metadata_uses_header_size_filename_and_episode(self):
        item = web_app.enrich_delivery_link({
            "quality": "1080p",
            "size": "verified",
            "url": "https://cdn.example/delivery",
            "filename": "Example.Show.S02E03.1080p.mkv",
            "content_length": str(1610612736),
        })
        self.assertEqual(item["size"], "1.50 GB")
        self.assertEqual(item["season"], "Season 2")
        self.assertEqual(item["kind"], "Episode 03")
        self.assertEqual(item["filename"], "Example.Show.S02E03.1080p.mkv")

    def test_archive_and_unknown_size_are_still_explicitly_labelled(self):
        item = web_app.enrich_delivery_link({
            "quality": "720p",
            "size": "",
            "url": "https://cdn.example/Show.Season.2.Complete.zip",
        })
        self.assertEqual(item["size"], "Size unavailable")
        self.assertEqual(item["season"], "Season 2")
        self.assertEqual(item["kind"], "Season Zip")

    def test_filename_stays_an_archive_when_an_opaque_delivery_url_follows_it(self):
        item = web_app.enrich_delivery_link({
            "filename": "Adarsh.Baal.Vidyalaya.S01.1080p.zip",
            "url": "https://pub-example.r2.dev/opaque-object",
            "size": "8.88 GB",
        })
        self.assertEqual(item["season"], "Season 1")
        self.assertEqual(item["kind"], "Season Zip")

    def test_movie_urls_with_server_tokens_do_not_become_tv_seasons(self):
        for url in (
            "https://s3.cdn.example/king-2026-1080p.mkv",
            "https://fxlinks.example/s1/abc123",
            "https://hubcloud.example/drive/xyz?s=4",
            "https://mirror.example/s5-download/file",
            "https://mirror.example/e01/file",
        ):
            with self.subTest(url=url):
                item = web_app.enrich_delivery_link({
                    "quality": "1080p",
                    "variant": "1080p WEB-DL Hindi/English",
                    "url": url,
                })
                self.assertEqual(item["season"], "")
                self.assertEqual(item["kind"], "Video file")
                row = type("MetaRow", (), {
                    "section": "1080p WEB-DL Hindi/English",
                    "listing_link": url,
                    "instant_link": url,
                })()
                meta = web_app.series_meta(row)
                self.assertEqual(meta["season"], "")
                self.assertEqual(meta["episode"], "")

