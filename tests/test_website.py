import copy
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from xml.etree import ElementTree
from unittest.mock import patch, AsyncMock
from datetime import date

from aiohttp.test_utils import AioHTTPTestCase

from website.content import Store, slugify
from website.editor import Editor, today
from website.__main__ import create_app


def config(path):
    return {"database": str(path), "bot_database": None, "bot_url": "https://t.me/kinojdun_bot",
            "max_bot_url": "https://max.ru/id5001170357_1_bot",
            "channel_url": "https://t.me/kinojdun_channel", "base_url": "http://127.0.0.1:8099",
            "public": False, "api_key": "", "api_base": "https://api.themoviedb.org/3",
            "sync_seconds": 3600, "batch_size": 2,
            "yandex_verification": "", "google_verification": "", "yandex_metrika_id": ""}


class EditorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "site.db")
        self.editor = Editor(self.store, config(Path(self.tmp.name) / "site.db"))
        self.release = (today() + timedelta(days=5)).isoformat()
        self.movie = {"id": 123, "title": "Тестовый фильм", "release_date": self.release, "status": "In Production", "overview": "Описание"}

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_daily_queue_persists_and_does_not_catch_up(self):
        for n in range(50):
            self.store.queue_title({"key": f"movie:{n}", "id": n, "media_type": "movie", "title": str(n)})
        with patch("website.content.today", return_value=date(2026, 10, 5)):
            self.assertEqual(self.store.release_catalog(3), 3)
            self.assertEqual(self.store.release_catalog(3), 0)
            self.store.db.close()
            self.store = Store(Path(self.tmp.name) / "site.db")
            self.assertEqual(self.store.release_catalog(3), 0)
        with patch("website.content.today", return_value=date(2026, 10, 10)):
            self.assertEqual(self.store.release_catalog(3), 3)
        self.assertEqual(len(self.store.catalog()), 6)
        self.assertEqual(len(self.store.catalog(False)), 50)

    def test_verified_seed_has_50_and_restart_preserves_removed_card_and_quota(self):
        self.store.seed_live_catalog()
        self.assertEqual(len(self.store.catalog(False)), 50)
        self.assertEqual(self.store.release_catalog(), 3)
        removed = self.store.catalog()[0]["key"]
        self.store.db.execute("DELETE FROM catalog WHERE key=?", (removed,))
        self.store.db.commit()
        self.store.seed_live_catalog()
        self.assertIsNone(self.store.catalog_item(removed, False))
        self.assertEqual(self.store.release_catalog(), 0)

    def test_quality_filter_allows_popular_unrated_future_titles(self):
        detail = {**self.movie, "poster_path": "/poster.jpg", "popularity": 10, "vote_count": 0, "vote_average": 0}
        self.assertTrue(self.editor.eligible("movie", detail))
        self.assertFalse(self.editor.eligible("movie", {**detail, "vote_count": 100, "vote_average": 4.5}))
        self.assertFalse(self.editor.eligible("movie", {**detail, "popularity": 0.2}))
        self.assertFalse(self.editor.eligible("movie", {**detail, "adult": True}))
        self.assertFalse(self.editor.eligible("movie", {**detail, "release_date": "1990-01-01"}))

    def test_russian_trailer_preferred_and_new_english_trailer_makes_news(self):
        detail = copy.deepcopy(self.movie)
        ru = {"official": True, "type": "Trailer", "site": "YouTube", "key": "russian1234", "iso_639_1": "ru", "published_at": "2026-09-01"}
        en = {**ru, "key": "english1234", "iso_639_1": "en", "published_at": "2026-10-01"}
        detail["videos"] = {"results": [ru]}
        self.editor.process("movie", detail)
        detail["videos"]["results"].append(en)
        self.editor.process("movie", detail)
        self.editor.process("movie", detail)
        self.assertEqual(self.store.snapshot("movie:123")["trailer"], "russian1234")
        self.assertEqual(sum(":trailer:" in a["fingerprint"] for a in self.store.articles()), 1)

    def test_news_immediately_opens_a_card_with_current_metadata(self):
        self.editor.process("movie", self.movie)
        card = self.store.catalog_item("movie:123")
        self.assertIsNotNone(card)
        self.assertEqual(card["title"], self.movie["title"])
        self.assertEqual(card["overview"], self.movie["overview"])
        self.assertEqual(card["release_date"], self.release)
        self.assertEqual(card["source_url"], "https://www.themoviedb.org/movie/123")
        self.editor.process("movie", {**self.movie, "status": "Post Production"})
        self.assertEqual(len(self.store.catalog()), 1)
        self.assertEqual(self.store.catalog_item("movie:123")["status"], "Post Production")

    def test_news_promotes_hidden_card_without_using_discovery_quota(self):
        for n in range(5):
            self.store.queue_title({"key": f"movie:{n}", "id": n, "media_type": "movie", "title": str(n)})
        item = {"key": "movie:4", "id": 4, "media_type": "movie", "title": "New trailer", "overview": "Plot"}
        self.store.publish("trailer:4", "A trailer", "movies", "Trailer", [],
                           "https://www.themoviedb.org/movie/4", media_type="movie", tmdb_id=4, item=item)
        self.assertEqual(self.store.catalog_item("movie:4")["overview"], "Plot")
        self.assertEqual(self.store.release_catalog(3), 3)
        self.assertEqual(self.store.release_catalog(3), 0)
        self.store.publish("date:6", "Date announced", "series", "Date", [],
                           "https://www.themoviedb.org/tv/6", media_type="tv", tmdb_id=6)
        self.assertIsNotNone(self.store.catalog_item("tv:6"))
        # The remaining discovery card can still open on the next day.
        with patch("website.content.today", return_value=today() + timedelta(days=1)):
            self.assertEqual(self.store.release_catalog(3), 1)

    def test_backfill_repairs_old_news_and_distinguishes_movie_and_series_ids(self):
        self.editor.process("movie", self.movie)
        self.store.publish("tv:123:news", "Series", "series", "Update", [],
                           "https://www.themoviedb.org/tv/123", media_type="tv", tmdb_id=123)
        self.store.publish("general", "Collection", "news", "Collection", [], "https://t.me/channel")
        self.store.db.execute("DELETE FROM catalog")
        self.store.db.commit()
        self.store.restore_news_cards()
        self.store.restore_news_cards()
        self.assertEqual({t["key"] for t in self.store.catalog()}, {"movie:123", "tv:123"})
        self.assertEqual(self.store.catalog_item("movie:123")["title"], self.movie["title"])
        self.assertEqual(len(self.store.articles()), 3)

    def test_slugify_transliteration(self):
        self.assertEqual(slugify("«Фоллаут»: дата выхода — 15.11.2026"), "follaut-data-vyhoda-15-11-2026")
        self.assertEqual(slugify("Очень странные дела 5"), "ochen-strannye-dela-5")
        self.assertEqual(slugify("Dune: Part Two"), "dune-part-two")

    def test_restart_does_not_duplicate_posts(self):
        self.editor.process("movie", self.movie)
        self.store.db.close()
        self.store = Store(Path(self.tmp.name) / "site.db")
        self.editor = Editor(self.store, config(Path(self.tmp.name) / "site.db"))
        self.editor.process("movie", self.movie)
        self.assertEqual(len(self.store.articles()), 1)

    def test_catalog_restart_preserves_live_dates_and_removed_titles(self):
        with patch("website.content.today", return_value=date(2026, 10, 5)):
            self.store.seed_catalog("https://t.me/kinojdun_bot")
            item = self.store.snapshot("movie:1170608")
            item["release_date"] = "2027-01-01"
            item["status"] = "Post Production"
            self.store.save_title(item["key"], item)
            self.store.delete_title("tv:224377")
            self.store.db.close()
            self.store = Store(Path(self.tmp.name) / "site.db")
            self.store.seed_catalog("https://t.me/kinojdun_bot")
            self.assertEqual(self.store.snapshot(item["key"]), item)
            self.assertIsNone(self.store.snapshot("tv:224377"))

    def test_catalog_preserves_existing_snapshot_before_first_seed(self):
        item = {"key": "movie:1170608", "release_date": "2027-01-01", "title": "Обновлённый фильм"}
        self.store.save_title(item["key"], item)
        with patch("website.content.today", return_value=date(2026, 10, 5)):
            self.store.seed_catalog("https://t.me/kinojdun_bot")
        self.assertEqual(self.store.snapshot(item["key"]), item)

    def test_catalog_never_seeds_expired_dates(self):
        with patch("website.content.today", return_value=date(2027, 1, 1)):
            self.store.seed_catalog("https://t.me/kinojdun_bot")
            self.assertEqual(self.store.titles(), [])
            self.assertEqual(self.store.articles(), [])

    def test_changed_date_publishes_old_and_new_dates(self):
        self.editor.process("movie", self.movie)
        changed = {**self.movie, "release_date": (today() + timedelta(days=20)).isoformat()}
        self.editor.process("movie", changed)
        self.assertEqual(len(self.store.articles()), 2)
        changed_article = next(a for a in self.store.articles() if "изменилась" in a["title"])
        self.assertIn("Ранее", changed_article["body"])
        self.assertEqual(self.store.snapshot("movie:123")["release_date"], changed["release_date"])

    def test_series_first_air_date_is_not_a_new_season_date(self):
        tv = {"id": 8, "name": "Сериал", "first_air_date": "2010-01-01", "status": "Returning Series"}
        self.editor.process("tv", tv)
        self.assertEqual(len(self.store.articles()), 0)
        tv["next_episode_to_air"] = {"air_date": self.release, "season_number": 4, "episode_number": 3}
        self.editor.process("tv", tv)
        self.assertIn("3-м эпизоде 4-го сезона", self.store.articles()[0]["summary"])

    def test_episode_rollover_is_not_a_postponement(self):
        tv = {"id": 8, "name": "Гангстерленд", "next_episode_to_air":
              {"air_date": self.release, "season_number": 2, "episode_number": 3}}
        self.editor.process("tv", tv)
        tv["next_episode_to_air"] = {"air_date": (today() + timedelta(days=12)).isoformat(),
                                     "season_number": 2, "episode_number": 4}
        self.editor.process("tv", tv)
        articles = self.store.articles()
        self.assertTrue(any("4-я серия" in a["title"] for a in articles))
        self.assertFalse(any("изменилась" in a["title"] for a in articles))

    def test_legacy_episode_news_repaired_without_changing_url(self):
        summary = "В каталоге TMDB указана дата 09.10.2026. Речь о 4-м эпизоде 2-го сезона."
        self.store.publish("tmdb:tv:8:date:2026-10-09", "«Гангстерленд»: дата выхода — 09.10.2026",
                           "series", summary, [summary], "https://www.themoviedb.org/tv/8",
                           media_type="tv", tmdb_id=8, release_date="2026-10-09")
        before = self.store.articles()[0]
        self.store.repair_episode_articles()
        after = self.store.articles()[0]
        self.assertEqual(before["slug"], after["slug"])
        self.assertEqual(before["published"], after["published"])
        self.assertIn("2-й сезон, 4-я серия", after["title"])
        self.assertIn("Это дата очередной серии, а не премьера нового сезона.", after["body"])
        self.store.repair_episode_articles()
        self.assertEqual(after, self.store.articles()[0])

    def test_no_dates_or_adult_content_do_not_generate_release_news(self):
        for detail in ({**self.movie, "release_date": "invalid"}, {**self.movie, "adult": True}):
            self.editor.process("movie", detail)
        self.assertEqual(len(self.store.articles()), 0)

    def test_only_new_official_trailers_publish(self):
        detail = copy.deepcopy(self.movie)
        self.editor.process("movie", detail)
        detail["videos"] = {"results": [{"official": False, "type": "Trailer", "site": "YouTube", "key": "abcdefghijk"}]}
        self.editor.process("movie", detail)
        self.assertEqual(len(self.store.articles()), 1)
        detail["videos"]["results"][0]["official"] = True
        self.editor.process("movie", detail)
        self.editor.process("movie", detail)
        self.assertEqual(len(self.store.articles()), 2)

    def test_rollover_episode_keeps_today_release_event(self):
        self.store.save_title("tv:9", {"release_date": today().isoformat(), "media_type": "tv", "id": 9})
        self.editor.process("tv", {"id": 9, "name": "Сериал", "first_air_date": "2010-01-01"})
        self.assertTrue(any(a['fingerprint'] == f'tmdb:tv:9:release:{today().isoformat()}' for a in self.store.articles()))

    def test_channel_import_filters_moderation_and_bad_digest(self):
        path = Path(self.tmp.name) / "bot.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE channel_posts (title, post_text, status, credibility, is_sponsored, content_hash, event_type, published_at)")
            for status, credibility, sponsored, key in (("published", "confirmed", 0, "ok"), ("pending", "confirmed", 0, "pending"), ("published", "rumor", 0, "rumor"), ("published", "confirmed", 1, "ad")):
                db.execute("INSERT INTO channel_posts VALUES (?,?,?,?,?,?,?,?)", ("Заголовок", "<b>Текст новости</b>", status, credibility, sponsored, key, "news", "2026-10-04 10:00:00"))
            db.execute("INSERT INTO channel_posts VALUES (?,?,?,?,?,?,?,?)", ("Неделя", "04.10.2026 – 10.10.2026\n01.09.2026 — Старый фильм", "published", "confirmed", 0, "bad", "weekly_digest", "2026-10-04 10:00:00"))
            db.commit()
        self.assertEqual(self.store.import_channel(path, "https://t.me/channel"), 1)
        self.assertEqual(self.store.import_channel(path, "https://t.me/channel"), 0)
        self.assertEqual(len(self.store.articles()), 1)
        self.assertIn("<b>", self.store.articles()[0]["body"])
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM channel_posts").fetchone()[0], 5)

    def test_corrupted_daily_digest_purged_and_summary_clean(self):
        path = Path(self.tmp.name) / "bot_corrupted.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE channel_posts (title, post_text, status, credibility, is_sponsored, content_hash, event_type, published_at)")
            # Corrupted post with talk show / d2d6d01c
            bad_text = "🍿 Что выходит сегодня — 06.10.2026\n\nСобрали главные кино- и телепремьеры сегодняшнего дня:\n\n📺 С добрым мифическим утром\n   └ комедия"
            db.execute("INSERT INTO channel_posts VALUES (?,?,?,?,?,?,?,?)",
                       ("Что выходит сегодня — 06.10.2026", bad_text, "published", "confirmed", 0, "hash_d2d6d01c", "daily_digest", "2026-10-06 09:30:00"))
            # Valid digest
            good_text = "🎬 <b>Сегодня на экране · 07.10.2026</b>\n\n<b>Укрытие</b>\n★ 8.4/10 · TMDB\n2 сезон · 1 серия\n\nВсе даты и подробности на KinoЖдун ↗"
            db.execute("INSERT INTO channel_posts VALUES (?,?,?,?,?,?,?,?)",
                       ("Сегодня на экране — 07.10.2026", good_text, "published", "confirmed", 0, "good_digest", "daily_digest", "2026-10-07 09:30:00"))
            db.commit()

        # Import: the bad one must be skipped/deleted, good one imported
        imported = self.store.import_channel(path, "https://t.me/channel")
        self.assertEqual(imported, 1)
        articles = self.store.articles()
        self.assertTrue(any("07.10.2026" in a["title"] for a in articles))
        self.assertFalse(any("d2d6d01c" in a["slug"] or "мифическим утром" in a["body"] for a in articles))

        # Check clean summary
        valid_art = next(a for a in articles if "07.10.2026" in a["title"])
        self.assertNotIn("фа", valid_art["summary"])
        self.assertFalse(valid_art["summary"].endswith(" "))
        self.assertTrue(len(valid_art["summary"]) <= 180)

    def test_digest_import_and_article_page_preserves_card_links(self):
        from website.views import sanitize_paragraph_html, article_page
        path = Path(self.tmp.name) / "bot_digest_links.db"
        payload_data = [
            {"title": "В Филадельфии всегда солнечно", "media_type": "tv", "tmdb_id": 2710, "poster_path": "/philly.jpg"},
            {"title": "ФБР", "media_type": "tv", "tmdb_id": 80748, "poster_path": "/fbi.jpg"}
        ]
        post_text_html = (
            "🎬 <b>Сегодня на экране · 06.10.2026</b>\n\n"
            '<b><a href="https://kinojdun.ru/title/tv/2710">В Филадельфии всегда солнечно</a></b>\n★ 8.2/10 · TMDB\nСледующая серия 12.10.2026\n\n'
            '<b><a href="https://kinojdun.ru/title/tv/80748">ФБР</a></b>\n★ 7.9/10 · TMDB\nСледующая серия 12.10.2026\n\n'
            '<a href="https://kinojdun.ru/calendar">Все даты и подробности на KinoЖдун ↗</a>'
        )
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE channel_posts (title, post_text, status, credibility, is_sponsored, content_hash, event_type, published_at, payload)")
            db.execute("INSERT INTO channel_posts VALUES (?,?,?,?,?,?,?,?,?)",
                       ("Что посмотреть — 06.10.2026", post_text_html, "published", "confirmed", 0,
                        "hash_digest_links", "daily_digest", "2026-10-06 09:30:00", json.dumps(payload_data, ensure_ascii=False)))
            db.commit()

        imported = self.store.import_channel(path, "https://t.me/channel")
        self.assertEqual(imported, 1)

        articles = self.store.articles()
        art = next(a for a in articles if "Что посмотреть" in a["title"])
        body = json.loads(art["body"])

        # Check relative card links and calendar links are present in body
        self.assertTrue(any('/title/tv/2710' in p for p in body))
        self.assertTrue(any('/title/tv/80748' in p for p in body))
        self.assertTrue(any('/calendar' in p for p in body))

        # Check news cards were created for items in payload
        self.assertIsNotNone(self.store.catalog_item("tv:2710", False))
        self.assertIsNotNone(self.store.catalog_item("tv:80748", False))

        # Test article_page renders clickable links in HTML
        cfg = config(Path(self.tmp.name) / "site.db")
        html_page = article_page(self.store, cfg, art)
        self.assertIn('<a href="/title/tv/2710">', html_page)
        self.assertIn('<a href="/title/tv/80748">', html_page)
        self.assertIn('<a href="/calendar">', html_page)

        # Test repair_digest_links upgrades legacy plain text articles
        self.store.save_title("tv:220542", {"key": "tv:220542", "id": 220542, "media_type": "tv", "title": "Монолог фармацевта"})
        legacy_plain_body = [
            "🎬 Что посмотреть · 6 октября",
            "Монолог фармацевта\n★ 8.6/10 · TMDB\nСледующая серия 09.10.2026",
            "Все даты и подробности на KinoЖдун ↗"
        ]
        self.store.publish("legacy:plain:digest", "Что посмотреть — 06.10.2026", "news",
                           "Главные премьеры дня", legacy_plain_body, "https://t.me/channel")
        self.store.repair_digest_links()

        repaired_art = self.store.article(slugify("Что посмотреть — 06.10.2026") + "-" + hashlib.sha256(b"legacy:plain:digest").hexdigest()[:8])
        self.assertIsNotNone(repaired_art)
        repaired_body = json.loads(repaired_art["body"])
        self.assertTrue(any('/title/tv/220542' in p for p in repaired_body))
        self.assertTrue(any('/calendar' in p for p in repaired_body))


class CatalogSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_news_card_metadata_retries_tmdb_and_does_not_create_archive_news(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "site.db")
            store.state("catalog_selected", "yes")
            store.publish("channel:old", "Project", "movies", "Update", [],
                          "https://www.themoviedb.org/movie/777", media_type="movie", tmdb_id=777)
            editor = Editor(store, {**config(Path(directory) / "site.db"), "api_key": "test", "catalog_size": 50})
            async def failing_fetch(endpoint, **params):
                raise RuntimeError("TMDB temporarily unavailable")
            editor.fetch = failing_fetch
            await editor.sync()
            self.assertTrue(store.catalog_item("movie:777")["needs_details"])
            self.assertIn("temporarily unavailable", store.state("sync_error"))
            async def fetch(endpoint, **params):
                self.assertEqual(endpoint, "/movie/777")
                return {"id": 777, "title": "Real project title", "overview": "Real plot",
                        "poster_path": "/poster.jpg", "popularity": 0.1, "vote_count": 100,
                        "vote_average": 4, "release_date": "2000-01-01", "status": "Released"}
            editor.fetch = fetch
            await editor.sync()
            await editor.sync()
            card = store.catalog_item("movie:777")
            self.assertEqual(card["title"], "Real project title")
            self.assertEqual(card["overview"], "Real plot")
            self.assertNotIn("needs_details", card)
            self.assertEqual(len(store.articles()), 1)
            self.assertEqual(store.state("sync_error"), "")
            store.db.close()

    async def test_live_pipeline_selects_50_and_opens_three_without_duplicate_news(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "site.db")
            cfg = {**config(Path(directory) / "site.db"), "api_key": "test", "catalog_size": 50}
            editor = Editor(store, cfg)
            video_key = None

            async def fetch(endpoint, **params):
                if endpoint.startswith("/discover/"):
                    return {"results": [{"id": n, "popularity": 100-n, "vote_average": 8, "vote_count": 100} for n in range(1, 26)]}
                if endpoint == "/tv/on_the_air":
                    return {"results": []}
                tmdb_id = int(endpoint.split("/")[-1])
                media = endpoint.split("/")[1]
                videos = [{"official": True, "type": "Trailer", "site": "YouTube", "key": video_key, "iso_639_1": "ru"}] if video_key else []
                return {"id": tmdb_id, "title": f"Фильм {tmdb_id}", "name": f"Сериал {tmdb_id}", "overview": "Описание", "poster_path": "/poster.jpg", "popularity": 100-tmdb_id, "vote_average": 8, "vote_count": 100,
                        "release_date": (today()+timedelta(days=7)).isoformat(), "first_air_date": (today()+timedelta(days=7)).isoformat(), "videos": {"results": videos}}

            editor.fetch = fetch
            await editor.sync()
            self.assertEqual(len(store.catalog(False)), 50)
            self.assertEqual(len(store.catalog()), 3)
            self.assertTrue(store.state("catalog_selected"))
            video_key = "russian1234"
            await editor.sync()
            await editor.sync()
            self.assertEqual(len(store.catalog()), 3)
            self.assertEqual(sum(":trailer:" in a["fingerprint"] for a in store.articles(limit=100)), 3)
            store.db.close()


class WebsiteHTTPTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = config(Path(self.tmp.name) / "site.db")
        return create_app(self.cfg)

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self.tmp.cleanup()

    async def test_hidden_card_404_then_public_embed_and_sitemap(self):
        from website.__main__ import STORE
        store = self.app[STORE]
        item = {"key": "movie:123", "id": 123, "media_type": "movie", "title": "Карточка", "overview": "Описание", "source_url": "https://www.themoviedb.org/movie/123", "trailer": "russian1234", "trailer_language": "ru"}
        store.queue_title(item)
        response = await self.client.get("/title/movie/123")
        self.assertEqual(response.status, 404)
        store.release_catalog()
        response = await self.client.get("/title/movie/123")
        self.assertEqual(response.status, 200)
        text = await response.text()
        self.assertIn("youtube-nocookie.com/embed/russian1234", text)
        self.assertIn("На русском языке", text)
        response = await self.client.get("/sitemap.xml")
        self.assertIn("/title/movie/123", await response.text())
        response = await self.client.get("/movies")
        self.assertIn("/title/movie/123", await response.text())

    async def test_news_creates_public_card_and_link_and_sitemap_entry(self):
        from website.__main__ import STORE
        store = self.app[STORE]
        editor = Editor(store, self.cfg)
        for media in ("movie", "tv"):
            detail = {"id": 99999, "title": "Project", "name": "Series", "overview": "Plot",
                      "release_date": (today() + timedelta(days=7)).isoformat(),
                      "next_episode_to_air": {"air_date": (today() + timedelta(days=7)).isoformat()}}
            editor.process(media, detail)
            response = await self.client.get(f"/title/{media}/99999")
            self.assertEqual(response.status, 200)
            article = next(a for a in store.articles() if a["tmdb_id"] == 99999 and a["media_type"] == media)
            response = await self.client.get("/news/" + article["slug"])
            self.assertIn(f'/title/{media}/99999', await response.text())
        response = await self.client.get("/sitemap.xml")
        xml = await response.text()
        self.assertIn("/title/movie/99999", xml)
        self.assertIn("/title/tv/99999", xml)

    async def test_project_history_pages_all_news_and_filters_by_identity(self):
        from website.__main__ import STORE
        store = self.app[STORE]
        for n in range(25):
            store.publish(f"history:{n}", f"Project news {n:02d}", "movies", "Summary", [],
                          "https://www.themoviedb.org/movie/99999", media_type="movie", tmdb_id=99999,
                          published=f"2026-09-{n+1:02d}T12:00:00+00:00")
        store.publish("other-type", "UNRELATED SERIES", "series", "Summary", [],
                      "https://www.themoviedb.org/tv/99999", media_type="tv", tmdb_id=99999)
        # These newer unrelated articles previously pushed the title's history out of the global limit.
        template = store.article(store.articles(limit=1)[0]["slug"])
        columns = list(template)
        sql = "INSERT INTO articles (" + ",".join(columns) + ") VALUES (" + ",".join("?" for _ in columns) + ")"
        store.db.executemany(sql, [tuple({**template, "slug": f"unrelated-{n}", "fingerprint": f"unrelated-{n}",
                                         "tmdb_id": 123456, "title": "UNRELATED ARTICLE"}[c] for c in columns) for n in range(510)])
        store.db.commit()
        response = await self.client.get("/title/movie/99999")
        html = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn("История новостей", html)
        self.assertEqual(html.count('class="news-card '), 20)
        self.assertLess(html.index("Project news 24"), html.index("Project news 23"))
        self.assertNotIn("UNRELATED SERIES", html)
        self.assertNotIn("UNRELATED ARTICLE", html)
        self.assertIn("?news_page=2#news-history", html)
        response = await self.client.get("/title/movie/99999?news_page=2")
        html = await response.text()
        self.assertEqual(html.count('class="news-card '), 5)
        self.assertIn("Project news 00", html)
        self.assertIn("?news_page=1#news-history", html)
        self.assertNotIn("Project news 24", html)

    async def test_bot_title_link_creates_card_without_fake_news_and_survives_refresh(self):
        from website.__main__ import STORE
        self.cfg["api_key"] = "test"
        detail = {"id": 99999, "name": "Series from bot", "overview": "Plot",
                  "poster_path": "/poster.jpg", "popularity": 0.1, "vote_count": 100,
                  "vote_average": 4, "first_air_date": "2000-01-01", "status": "Ended"}
        with patch.object(Editor, "fetch", new=AsyncMock(return_value=detail)) as fetch:
            response = await self.client.get("/title/tv/99999")
            self.assertEqual(response.status, 200)
            self.assertIn("Series from bot", await response.text())
            response = await self.client.get("/title/tv/99999")
            self.assertEqual(response.status, 200)
            fetch.assert_awaited_once()
        store = self.app[STORE]
        self.assertTrue(store.catalog_item("tv:99999")["bot_linked"])
        self.assertEqual(store.title_articles_count("tv", 99999), 0)
        Editor(store, self.cfg).process("tv", detail)
        self.assertIsNotNone(store.catalog_item("tv:99999"))
        self.assertEqual(store.title_articles_count("tv", 99999), 0)

    async def test_bot_title_link_retries_failure_and_does_not_publish_invalid_titles(self):
        self.cfg["api_key"] = "test"
        with patch.object(Editor, "fetch", new=AsyncMock(side_effect=RuntimeError("TMDB вернул HTTP 404"))):
            response = await self.client.get("/title/movie/99999")
            self.assertEqual(response.status, 404)
        with patch.object(Editor, "fetch", new=AsyncMock(side_effect=RuntimeError("TMDB вернул HTTP 503"))):
            response = await self.client.get("/title/movie/99999")
            self.assertEqual(response.status, 503)
        with patch.object(Editor, "fetch", new=AsyncMock(return_value={"id": 99999, "title": "Valid", "overview": "Plot"})):
            response = await self.client.get("/title/movie/99999")
            self.assertEqual(response.status, 200)

    async def test_all_routes_and_feeds(self):
        for path in ("/", "/news", "/movies", "/series", "/calendar", "/about", "/static/site.css", "/static/mascot.jpg", "/health"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200, path)
        for path in ("/sitemap.xml", "/feed.xml", "/dzen/rss.xml", "/dzen.xml"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200, path)
            ElementTree.fromstring(await response.text())


    async def test_article_has_server_rendered_content_and_schema(self):
        feed = await self.client.get("/feed.xml")
        root = ElementTree.fromstring(await feed.text())
        url = root.find("channel/item/link").text
        response = await self.client.get(url.removeprefix(self.cfg["base_url"]))
        text = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn('application/ld+json', text)
        self.assertIn('rel="canonical"', text)
        self.assertIn("Подробнее о проекте", text)
        self.assertIn("https://t.me/kinojdun_bot", text)

    async def test_seo_meta_tags_and_breadcrumbs(self):
        feed = await self.client.get("/feed.xml")
        root = ElementTree.fromstring(await feed.text())
        url = root.find("channel/item/link").text
        response = await self.client.get(url.removeprefix(self.cfg["base_url"]))
        text = await response.text()
        self.assertIn('name="twitter:card"', text)
        self.assertIn('BreadcrumbList', text)
        self.assertIn('Открыть бота', text)

    async def test_search_escapes_input_and_is_not_indexed(self):
        response = await self.client.get("/news", params={"q": '"><script>alert(1)</script>'})
        text = await response.text()
        self.assertNotIn("<script>alert(1)</script>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("noindex, follow", text)
        self.assertIn("Пока ничего не нашлось", text)

    async def test_local_indexing_is_disabled_and_real_404(self):
        response = await self.client.get("/robots.txt")
        self.assertIn("Disallow: /", await response.text())
        response = await self.client.get("/news/missing")
        self.assertEqual(response.status, 404)
        self.assertIn("Эта сцена не найдена", await response.text())

    async def test_movies_and_series_have_content(self):
        for path, label in (("/movies", "Фильмы"), ("/series", "Сериалы")):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            text = await response.text()
            self.assertIn("poster-card", text)
            self.assertIn(label, text)
            self.assertNotIn("Пока ничего не нашлось", text)

    async def test_sync_failure_retains_content_and_reports_status(self):
        response = await self.client.get("/health")
        data = await response.json()
        self.assertEqual(data["articles"], 19)
        self.assertEqual(data["titles"], 16)
        self.assertIn("TMDB_API_KEY", data["sync_error"])
        self.assertNotIn("api_key", data)

    async def test_calendar_has_no_past_premieres_and_purges_obsolete(self):
        response = await self.client.get("/calendar")
        self.assertEqual(response.status, 200)
        html = await response.text()
        # Verify obsolete/past titles are absent
        self.assertNotIn("Разделение", html)
        self.assertNotIn("Белый лотос", html)
        self.assertNotIn("Пламя и пепел", html)
        self.assertNotIn("Трон: Арес", html)
        # Verify genuine upcoming titles are present
        self.assertIn("Мстители: Доктор Дум", html)
        self.assertIn("Дюна: Часть третья", html)
        self.assertIn("Кэрри", html)
        self.assertIn("Бегущий по лезвию 2099", html)


class CatalogHTTPTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = {**config(Path(self.tmp.name) / "site.db"), "catalog_size": 50, "daily_cards": 3}
        return create_app(self.cfg)

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self.tmp.cleanup()

    async def test_initial_collection_is_visible_and_filters_match_data(self):
        from website.__main__ import STORE
        items = self.app[STORE].catalog()
        seed = json.loads(Path("website/catalog_seed.json").read_text(encoding="utf-8"))
        expected_keys = {t["key"] for t in seed["titles"]} | {f"{m}:{i}" for m, i in self.app[STORE].news_titles()}
        self.assertEqual({t["key"] for t in items}, expected_keys)
        for route, count in (("/catalog", len(items)),
                             ("/movies", sum(t["media_type"] == "movie" for t in items)),
                             ("/series", sum(t["media_type"] == "tv" for t in items))):
            response = await self.client.get(route)
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.text()).count('class="poster-card"'), count)
        expected = [t for t in items if t['media_type'] == 'movie' and t.get('votes',0) >= 50 and (t.get('rating') or 0) >= 8 and 'фантастика' in t.get('genres', [])]
        response = await self.client.get('/catalog', params={'type':'movie','rating':'8','genre':'фантастика','sort':'rating'})
        text = await response.text()
        self.assertEqual(text.count('class="poster-card"'), len(expected))
        self.assertIn('noindex, follow', text)
        response = await self.client.get('/catalog', params={'q':'Обитель зла'})
        self.assertEqual((await response.text()).count('class="poster-card"'), 1)
        response = await self.client.get('/catalog', params={'q':'nonexistent-title'})
        self.assertIn('Ничего не нашлось', await response.text())

    async def test_project_layout_and_asset_versioning(self):
        from website.__main__ import STORE
        from website.views import ASSET_VERSION
        item = next(t for t in self.app[STORE].catalog() if t.get('trailer'))
        response = await self.client.get(f"/title/{item['media_type']}/{item['id']}")
        text = await response.text()
        self.assertIn('project-grid', text)
        self.assertIn('id="trailer"', text)
        self.assertIn('youtube-nocookie.com/embed/', text)
        self.assertIn('/static/site.css?v=' + ASSET_VERSION, text)
        self.assertIn('Бот напомнит о предстоящей премьере', text)
        self.assertIn('История новостей', text)
        self.assertIn('id="news-history"', text)
        response = await self.client.get('/health')
        data = await response.json()
        self.assertEqual(data['cards_published'], len(self.app[STORE].catalog()))
        self.assertEqual(data['cards_queued'], 0)

    async def test_public_seo_preserves_existing_metrika_and_verification(self):
        self.cfg.update(public=True, base_url="https://kinojdun.ru",
                        yandex_metrika_id="113425218",
                        google_verification="existing-google", yandex_verification="existing-yandex")
        response = await self.client.get('/')
        html = await response.text()
        self.assertIn('content="index, follow, max-image-preview:large"', html)
        self.assertEqual(html.count('ym(113425218,"init"'), 1)
        self.assertIn('data-metrika-id="113425218"', html)
        self.assertIn('content="existing-google"', html)
        self.assertIn('content="existing-yandex"', html)
        response = await self.client.get('/catalog?q=test')
        self.assertIn('content="noindex, follow"', await response.text())

    async def test_www_redirect_preserves_path_query_and_local_access(self):
        self.cfg.update(public=True, base_url="https://kinojdun.ru")
        response = await self.client.get('/catalog?q=%D0%BA%D0%B8%D0%BD%D0%BE&sort=rating',
                                         headers={'Host': 'www.kinojdun.ru'}, allow_redirects=False)
        self.assertEqual(response.status, 301)
        self.assertEqual(response.headers['Location'], 'https://kinojdun.ru/catalog?q=%D0%BA%D0%B8%D0%BD%D0%BE&sort=rating')
        response = await self.client.get('/catalog', headers={'Host': 'kinojdun.ru'})
        self.assertEqual(response.status, 200)
        self.cfg['public'] = False
        response = await self.client.get('/catalog', headers={'Host': 'www.kinojdun.ru'})
        self.assertEqual(response.status, 200)

    async def test_card_metadata_answers_release_query_without_changing_heading(self):
        from website.__main__ import STORE
        from website.editor import date_ru
        for media in ('movie', 'tv'):
            item = next(t for t in self.app[STORE].catalog() if t['media_type'] == media)
            response = await self.client.get(f"/title/{media}/{item['id']}")
            html = await response.text()
            self.assertIn('дата выхода', html.split('</title>')[0])
            self.assertIn(f'<h1>{item["title"]}</h1>', html)
            self.assertIn(f'rel="canonical" href="http://127.0.0.1:8099/title/{media}/{item["id"]}"', html)
            release = item.get('first_release') if media == 'movie' else item.get('release_date')
            if release:
                self.assertIn(date_ru(release), html.split('name="description"')[1].split('>')[0])

    async def test_footer_social_links_and_service_pages(self):
        response = await self.client.get('/')
        self.assertEqual(response.status, 200)
        html = await response.text()
        self.assertIn('footer-links', html)
        self.assertIn('footer-social-tg', html)
        self.assertIn('footer-social-vk', html)
        self.assertIn('footer-social-yt', html)
        self.assertIn('footer-social-dzen', html)
        self.assertIn('footer-social-ig', html)
        self.assertIn('footer-bot-tg', html)
        self.assertIn('footer-bot-vk', html)
        self.assertIn('footer-bot-max', html)
        self.assertIn('https://t.me/kinojdun_channel', html)
        self.assertIn('https://vk.ru/club242059739', html)
        self.assertIn('https://youtube.com/@kinojdun', html)
        self.assertIn('https://dzen.ru/id/6ac51db3089f1b4285477e70', html)
        self.assertIn('https://instagram.com/kinojdun', html)
        self.assertIn('https://max.ru/id5001170357_1_bot', html)
