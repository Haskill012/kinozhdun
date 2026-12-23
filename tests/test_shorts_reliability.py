import asyncio
from datetime import date, datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import Settings
from bot.scheduler import jobs
from bot.services import instagram_publisher as ig, magazine as m, shorts_quality as quality
from bot.services import shorts_writer, shorts_slot, evening_delivery
from bot.services.shorts_publisher import ShortsPublisher


def test_partial_delivery_alert_lists_only_failed_platforms(monkeypatch):
    bot = Mock(send_message=AsyncMock())
    settings = SimpleNamespace(ADMIN_USER_IDS=[11], MAX_CHANNEL_POSTING_ENABLED=True,
                               VK_ACCESS_TOKEN="test", VK_GROUP_ID="1")
    publisher = ShortsPublisher(settings, bot)
    publisher.publish_to_vk_stories = AsyncMock(return_value=12)
    publisher.publish_to_vk_wall = Mock(return_value=13)
    publisher.publish_to_max_channel = AsyncMock(return_value=None)
    for module, name in [("instagram", "InstagramPublisher"), ("youtube", "YouTubePublisher"),
                         ("tiktok", "TiktokPublisher")]:
        client = Mock()
        client.is_configured.return_value = module == "instagram"
        client.publish_short = AsyncMock(side_effect=RuntimeError("private response"))
        monkeypatch.setattr(f"bot.services.{module}_publisher.{name}", Mock(return_value=client))
    post = SimpleNamespace(id=126, title="Тест", tmdb_id=12, media_type="movie")
    asyncio.run(publisher.distribute_all_channels(post, None))
    bot.send_message.assert_awaited_once()
    message = bot.send_message.await_args.kwargs["text"]
    assert "Instagram" in message and "MAX" in message
    assert not any(s in message for s in ("VK", "private response", "YouTube", "TikTok"))


def test_reserve_precedes_each_slot():
    settings = Settings(TELEGRAM_BOT_TOKEN="dummy", TMDB_API_KEY="dummy")
    scheduler = jobs.setup_scheduler(Mock(), Mock(), Mock(), settings)
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    for idx, key in enumerate(("1000", "1230", "1900")):
        reserve = scheduler.get_job(f"shorts_reserve_{idx}")
        issue = scheduler.get_job(f"channel_daily_shorts_{idx}")
        assert reserve.kwargs["mode"] == "reserve-" + key
        assert (issue.trigger.get_next_fire_time(None, now) -
                reserve.trigger.get_next_fire_time(None, now)).total_seconds() == 5400


def test_reserve_reuse_and_revalidation(tmp_path, monkeypatch):
    day = date(2026, 12, 23)
    seen = {"movie": set()}
    monkeypatch.setattr(m, "slot", lambda d, mode: tmp_path / f"{d}-{mode}")
    monkeypatch.setattr(ShortsPublisher, "validate_short", staticmethod(lambda path: True))
    item = dict(id=8, title="Кит", media_type="movie", event=None)
    def render(work, mode, *args):
        assert mode == "story"
        path = work / "video.mp4"
        path.write_bytes(b"approved")
        quality.record(path, mode, "movie", 8)
        return dict(item=item, card=dict(edition=mode), telegram=False)
    build = Mock(side_effect=render)
    monkeypatch.setattr(m, "build", build)
    m.stage(day, "reserve-1000", seen, set())
    m.stage(day, "reserve-1230", seen, set())
    build.assert_called_once()
    folder, data = m.reserve(day, seen, set())
    assert data["item"] == item
    assert not m.reserve(day, {"movie": {8}}, set())
    assert not m.reserve(day, seen, {"кит"})
    assert not m.reserve(date(2026, 12, 25), seen, set())
    (folder/"video.mp4").write_bytes(b"changed")
    assert not m.reserve(day, seen, set())
    (folder/"magazine.json").write_text("{")
    assert not m.reserve(day, seen, set())


def response(status, payload):
    resp = SimpleNamespace(status=status, ok=status < 400, json=AsyncMock(return_value=payload),
                           text=AsyncMock(return_value=json.dumps(payload)))
    return SimpleResponse(resp)


class SimpleResponse:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *args):
        return False


def test_instagram_retries_unpublished_upload_only(monkeypatch, tmp_path):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    video = tmp_path / "video.mp4"
    video.write_bytes(b"test")
    session = Mock()
    payload = dict(access_token="test", upload_type="resumable")
    session.post.side_effect = [
        response(200, {"id":1, "uri":"first"}), response(400, {"type":"ProcessingFailedError"}),
        response(200, {"id":2, "uri":"second"}), response(200, {})]
    session.get.return_value = response(200, {"status_code":"FINISHED"})
    assert asyncio.run(ig._stage_reel(session, "base", "create", payload, video)) == "2"
    assert [c.args[0] for c in session.post.call_args_list] == ["create", "first", "create", "second"]
    session.post.side_effect = [response(403, {})]
    with pytest.raises(RuntimeError, match="403"):
        asyncio.run(ig._stage_reel(session, "base", "create", payload, video))
    assert session.post.call_count == 5


def test_max_only_replays_explicit_rejection(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    session = Mock()
    session.request.side_effect = [response(400, {"code":"attachment.not.ready"}) for _ in range(6)] + [
        response(200, {"success":True})]
    body = {"attachments":["same"]}
    assert asyncio.run(ShortsPublisher.send_max_video(session, {}, "POST", {}, body))["success"]
    assert all(c.kwargs["json"] is body for c in session.request.call_args_list)
    session.request.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        asyncio.run(ShortsPublisher.send_max_video(session, {}, "POST", {}, body))
    assert session.request.call_count == 8


@pytest.mark.parametrize("status,count", [(None, 1), ("failed", 1), ("published", 0)])
def test_admin_notified_for_unconfirmed_slot(monkeypatch, status, count):
    bot = Mock(send_message=AsyncMock())
    settings = SimpleNamespace(ADMIN_USER_IDS=[11])
    monkeypatch.setattr(jobs, "ChannelPublisher", Mock())
    monkeypatch.setattr(shorts_writer, "enabled", lambda: True)
    monkeypatch.setattr(shorts_slot, "publish_reserved_slot", AsyncMock(return_value=(False, None)))
    post = SimpleNamespace(status=status, id=4) if status else None
    monkeypatch.setattr(evening_delivery, "publish_evening_short", AsyncMock(return_value=post))
    asyncio.run(jobs.daily_shorts_job(bot, None, settings, edition="story"))
    assert bot.send_message.await_count == count
    if count:
        assert bot.send_message.await_args.kwargs["chat_id"] == 11
