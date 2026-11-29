import asyncio
import io
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from bot.config import Settings
from bot.scheduler.jobs import setup_scheduler
from bot.services import instagram_publisher as module
from bot.services.instagram_feed import frame_urls, render_card, synopsis_excerpt


def test_premiere_caption_uses_the_opening_of_the_synopsis():
    overview = "<p>Героиня возвращается домой. Там она получает письмо. Дальше раскрывается финал.</p>"
    assert synopsis_excerpt(overview, weekly=True) == "Героиня возвращается домой."
    assert synopsis_excerpt(overview, weekly=False) == "Героиня возвращается домой. Там она получает письмо."
    assert synopsis_excerpt("  ", weekly=False) == ""


def test_premiere_frames_exclude_text_artwork_and_duplicates():
    def picture(path, **extra):
        return {"file_path": path, "width": 1920, "aspect_ratio": 1.778, **extra}

    media = [picture("/poster.jpg"), picture("/frame1.jpg"), picture("/frame1.jpg"),
             picture("/promo.jpg", iso_639_1="en"), picture("/frame2.jpg"), picture("/frame3.jpg"),
             picture("/frame4.jpg")]
    assert [url.rsplit("/", 1)[-1] for url in frame_urls(media, "/poster.jpg")] == [
        "frame1.jpg", "frame2.jpg", "frame3.jpg"
    ]


def test_feed_schedule_uses_moscow_time():
    settings = Settings(TELEGRAM_BOT_TOKEN="test", TMDB_API_KEY="test",
                        INSTAGRAM_POSTING_ENABLED=True)
    scheduler = setup_scheduler(None, None, None, settings)
    tz = ZoneInfo("Europe/Moscow")
    monday = datetime(2026, 11, 30, 9, tzinfo=tz)
    wednesday = datetime(2026, 12, 2, 9, tzinfo=tz)
    carousel = scheduler.get_job("instagram_weekly_carousel").trigger
    poster = scheduler.get_job("instagram_premiere_poster").trigger
    assert carousel.get_next_fire_time(None, monday) == datetime(2026, 11, 30, 12, tzinfo=tz)
    assert poster.get_next_fire_time(None, monday) == datetime(2026, 12, 1, 18, 30, tzinfo=tz)
    assert poster.get_next_fire_time(None, wednesday) == datetime(2026, 12, 4, 18, 30, tzinfo=tz)


def test_render_feed_card(tmp_path):
    source = io.BytesIO()
    Image.new("RGB", (500, 750), "#ffad57").save(source, "JPEG")
    target = tmp_path / "card.jpg"
    render_card(source.getvalue(), "Длинное название фильма " * 7, "Фильм · 3 декабря", target)
    with Image.open(target) as card:
        assert (card.size, card.format, card.mode) == ((1080, 1350), "JPEG", "RGB")


@pytest.mark.parametrize("count", [1, 5])
def test_feed_reconciles_lost_publish_response(tmp_path, monkeypatch, count):
    monkeypatch.setenv("INSTAGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(module, "_load_effective_token", lambda token: token)
    created = []
    published = []

    class Session:
        @asynccontextmanager
        async def request(self, method, url, **kwargs):
            if url.endswith("/media_publish"):
                published.append(kwargs["data"]["creation_id"])
                raise TimeoutError
            if method == "POST":
                created.append(kwargs["data"])
                data = {"id": str(len(created))}
            else:
                data = {"status_code": "PUBLISHED" if url.rsplit("/", 1)[-1] in published else "FINISHED"}

            async def json(**kwargs):
                return data

            yield SimpleNamespace(status=200, json=json)

    @asynccontextmanager
    async def open_session(**kwargs):
        yield Session()

    monkeypatch.setattr(module.aiohttp, "ClientSession", open_session)
    monkeypatch.setattr(module.InstagramPublisher, "_connector", lambda self: None)
    publisher = module.InstagramPublisher(SimpleNamespace(INSTAGRAM_POSTING_ENABLED=True,
                                                           INSTAGRAM_USER_ID="1",
                                                           INSTAGRAM_ACCESS_TOKEN="EAA-test"))
    urls = [f"https://example.com/{index}.jpg" for index in range(count)]
    slot = "2026-11-30:test"
    with pytest.raises(TimeoutError):
        asyncio.run(publisher.publish_feed(slot, urls, "caption"))
    asyncio.run(publisher.publish_feed(slot, [], ""))
    asyncio.run(publisher.publish_feed(slot, urls, "caption"))

    assert publisher.feed_state(slot)[2] == 1
    if count == 1:
        assert len(created) == 1
        assert created[0]["image_url"] == urls[0]
        assert published == ["1"]
    else:
        assert [child["image_url"] for child in created[:-1]] == urls
        assert all(child["is_carousel_item"] == "true" for child in created[:-1])
        assert created[-1]["children"] == "1,2,3,4,5"
        assert created[-1]["media_type"] == "CAROUSEL"
        assert published == ["6"]
