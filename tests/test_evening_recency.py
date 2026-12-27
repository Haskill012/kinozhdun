import os
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from bot.services import evening_trailer as video


class FixedDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 18)


class EveningRecencyTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        freeze = patch.object(video, "date", FixedDate)
        freeze.start()
        self.addCleanup(freeze.stop)

    def test_windows_and_boundaries(self):
        today = FixedDate.today()
        self.assertEqual(video.recommendation_date_window("movie", today),
                         ("2023-12-18", "2026-12-18"))
        window = video.recommendation_date_window("tv", today)
        self.assertEqual(window, ("2021-12-18", "2026-12-18"))
        for raw, accepted in [("2021-12-18", True), ("2021-12-17", False),
                              ("2026-12-18", True), ("2026-12-19", False),
                              ("1969-11-10", False), ("unknown", False), (None, False)]:
            with self.subTest(raw=raw):
                self.assertEqual(video.is_recent_recommendation(
                    "tv", {"first_air_date": raw}, window), accepted)

    def test_existing_configuration_and_invalid_values(self):
        with patch.dict(os.environ, {"EVENING_MAX_MOVIE_AGE_YEARS": "2",
                                     "EVENING_MAX_TV_AGE_YEARS": "bad"}):
            self.assertEqual(video.recommendation_date_window("movie", FixedDate.today())[0],
                             "2024-12-18")
            self.assertEqual(video.recommendation_date_window("tv", FixedDate.today())[0],
                             "2021-12-18")

    def test_discovery_bounds_and_filter_before_trailer(self):
        for kind, discover_key, detail_key, start in (
            ("tv", "first_air_date", "first_air_date", "2021-12-18"),
            ("movie", "primary_release_date", "release_date", "2023-12-18"),
        ):
            with self.subTest(kind=kind), TemporaryDirectory() as directory:
                name_key = "name" if kind == "tv" else "title"
                details = {name_key: "Пример", "overview": "Описание сюжета.",
                           "production_companies": [{"name": "Studio"}]}
                responses = [
                    {"results": [{"id": 1}, {"id": 2}], "total_pages": 1},
                    {"id": 1, detail_key: "1969-11-10", **details},
                    {"id": 2, detail_key: start, **details},
                ]
                with patch.object(video, "tmdb", side_effect=responses) as tmdb, \
                     patch.object(video, "trailer_urls", return_value=["fake"]) as urls:
                    result = list(video.automatic_candidates(Path(directory), kind))
                self.assertEqual([item["id"] for item, _ in result], [2])
                self.assertEqual(tmdb.call_args_list[0].kwargs[f"{discover_key}.gte"], start)
                self.assertEqual(tmdb.call_args_list[0].kwargs[f"{discover_key}.lte"], "2026-12-18")
                self.assertEqual(urls.call_count, 1)
