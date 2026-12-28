import unittest
from unittest.mock import patch

import web_app


class TmdbPosterFallbackTests(unittest.TestCase):
    def test_query_fallback_is_used_for_matching_noisy_release_title(self):
        with patch.object(web_app, "tmdb_poster_url", side_effect=["", "https://image.tmdb.org/t/p/w154/ikka.jpg"]) as lookup:
            poster = web_app.tmdb_poster_for_candidate(
                "Ikka 2026 Bollywood Hindi Full Movie HD", "Ikka"
            )
        self.assertEqual(poster, "https://image.tmdb.org/t/p/w154/ikka.jpg")
        self.assertEqual(lookup.call_args_list[0].args[0], "Ikka 2026 Bollywood Hindi Full Movie HD")
        self.assertEqual(lookup.call_args_list[1].args[0], "Ikka")

    def test_query_fallback_never_applies_to_partial_word_match(self):
        with patch.object(web_app, "tmdb_poster_url", return_value="") as lookup:
            poster = web_app.tmdb_poster_for_candidate("Nikka Zaildar 4", "Ikka")
        self.assertEqual(poster, "")
        self.assertEqual(lookup.call_count, 1)

    def test_clean_title_removes_distribution_labels(self):
        title, year, _ = web_app.clean_movie_title_for_tmdb("Ikka 2026 Bollywood Hindi Full Movie HD")
        self.assertEqual(title, "Ikka")
        self.assertEqual(year, "2026")

    def test_clean_title_strips_curly_brace_languages_and_anime_label(self):
        title, year, is_series = web_app.clean_movie_title_for_tmdb(
            "Download The Daily Life of the Immortal King (Season 01 – 05) {Hindi-English-Chinese} Anime"
        )
        self.assertEqual(title, "The Daily Life of the Immortal King")
        self.assertEqual(year, "")
        self.assertTrue(is_series)

        # Keep legitimate words inside a real movie title intact.
        movie_title, movie_year, movie_is_series = web_app.clean_movie_title_for_tmdb(
            "The Chinese Connection (1972) 1080p BluRay"
        )
        self.assertEqual(movie_title, "The Chinese Connection")
        self.assertEqual(movie_year, "1972")
        self.assertFalse(movie_is_series)

    def test_short_query_fallback_does_not_apply_to_longer_tv_show_title(self):
        with patch.object(web_app, "tmdb_poster_url", return_value="") as lookup:
            poster = web_app.tmdb_poster_for_candidate(
                "Download The Daily Life of the Immortal King (Season 01 – 05) {Hindi-English-Chinese} Anime",
                "King",
            )
        self.assertEqual(poster, "")
        self.assertEqual(lookup.call_count, 1)

    def test_single_word_movie_does_not_outrank_longer_tv_title(self):
        movie_result = {"title": "King", "poster_path": "/king.jpg", "media_type": "movie", "popularity": 90}
        name_score = web_app._tmdb_best_name_score(movie_result, "The Daily Life of the Immortal King")
        total_score = web_app.tmdb_result_score(movie_result, "The Daily Life of the Immortal King", "", True)
        self.assertLess(name_score, 45)
        self.assertLess(total_score, 55)

    def test_tv_lookup_queries_only_tv_endpoint_and_movie_queries_only_movie(self):
        seen_urls = []

        class _FakeResp:
            def __init__(self, body):
                self._body = body
            def read(self, _n=-1):
                return self._body
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=4.0):
            seen_urls.append(req.full_url)
            return _FakeResp(b'{"results": []}')

        with patch.object(web_app, "TMDB_API_KEY", "test-key"), \
             patch.dict(web_app.TMDB_POSTER_CACHE, {}, clear=True), \
             patch.object(web_app, "urlopen", side_effect=fake_urlopen):
            web_app.tmdb_poster_url("Download The Daily Life of the Immortal King (Season 01 – 05) {Hindi-English-Chinese} Anime")
            web_app.tmdb_poster_url("Download King (2026) Hindi Movie 1080p WEB-DL")

        self.assertEqual(len(seen_urls), 2)
        self.assertIn("/3/search/tv?", seen_urls[0])
        self.assertIn("/3/search/movie?", seen_urls[1])


if __name__ == "__main__":
    unittest.main()

