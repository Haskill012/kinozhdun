from datetime import date
import unittest

from bot.services.season_dates import season_premiere_number


class ShortSeasonPremiereTests(unittest.TestCase):
    def setUp(self):
        self.pitt = {
            "first_air_date": "2025-01-09",
            "seasons": [
                {"season_number": 0, "air_date": "2026-02-01"},
                {"season_number": 1, "air_date": "2025-01-09"},
                {"season_number": 2, "air_date": "2026-01-08"},
            ],
            "next_episode_to_air": {
                "season_number": 2, "episode_number": 3, "air_date": "2026-01-22",
            },
        }

    def test_series_launch(self):
        self.assertEqual(season_premiere_number(self.pitt, date(2025, 1, 9)), 1)

    def test_new_season_launch(self):
        self.assertEqual(season_premiere_number(self.pitt, date(2026, 1, 8)), 2)

    def test_weekly_episode_is_not_a_premiere(self):
        self.assertIsNone(season_premiere_number(self.pitt, date(2026, 1, 22)))

    def test_unknown_date_is_not_a_premiere(self):
        self.assertIsNone(season_premiere_number(self.pitt, date(2026, 12, 12)))
        self.assertIsNone(season_premiere_number({}, date(2026, 12, 12)))

    def test_special_is_not_a_premiere(self):
        self.assertIsNone(season_premiere_number(self.pitt, date(2026, 2, 1)))

    def test_first_episode_can_supply_missing_season_start(self):
        details = dict(self.pitt, next_episode_to_air={
            "season_number": 3, "episode_number": 1, "air_date": "2027-02-01",
        })
        self.assertEqual(season_premiere_number(details, date(2027, 2, 1)), 3)
