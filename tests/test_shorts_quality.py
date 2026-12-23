import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.scheduler import jobs
from bot.services import evening_delivery, magazine, shorts_quality, shorts_slot, shorts_writer


def test_receipt_excludes_legacy_swapped_and_corrupt_files(tmp_path):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"old")
    assert not shorts_quality.approved(path, "movie", 1)
    shorts_quality.record(path, "story", "movie", 1)
    assert shorts_quality.approved(path, "movie", 1)
    receipt = shorts_quality.receipt(path)
    receipt.write_text(receipt.read_text().replace("vasily", "denis"))
    assert not shorts_quality.approved(path, "movie", 1)
    shorts_quality.record(path, "story", "movie", 1)
    assert not shorts_quality.approved(path, "movie", 2)
    assert not shorts_quality.approved(path, "movie", 1, guide=True)
    assert not shorts_quality.approved(path, "movie", 1, editions={"premiere"})
    path.write_bytes(b"new")
    assert not shorts_quality.approved(path, "movie", 1)
    shorts_quality.receipt(path).write_text("broken")
    assert not shorts_quality.approved(path, "movie", 1)


@pytest.mark.parametrize("enabled,status,edition,expected", [
    (True, None, None, "morning"), (True, "generation_failed", None, "morning"),
    (True, "failed", None, None), (True, "pending", None, None),
    (True, "published", None, None), (False, None, None, None),
    (False, None, "news", None), (True, None, "news", "news"),
    (True, None, "story", "story"),
])
def test_schedule(monkeypatch, enabled, status, edition, expected):
    post = SimpleNamespace(id=1, title='Кит', status=status) if status else None
    publisher = Mock(create_daily_premiere_short=AsyncMock(return_value=post))
    monkeypatch.setattr(jobs, "ChannelPublisher", Mock(return_value=publisher))
    monkeypatch.setattr(shorts_writer, "enabled", lambda: enabled)
    monkeypatch.setattr(shorts_slot, "publish_reserved_slot", AsyncMock(return_value=(False, None)))
    delivery = AsyncMock(return_value=None)
    monkeypatch.setattr(evening_delivery, "publish_evening_short", delivery)
    asyncio.run(jobs.daily_shorts_job(None, None, SimpleNamespace(), edition=edition))
    assert publisher.create_daily_premiere_short.await_count == int(enabled and edition is None)
    if expected:
        delivery.assert_awaited_once_with(publisher, edition=expected)
    else:
        delivery.assert_not_awaited()


@pytest.mark.parametrize("success", [False, True])
def test_reject_retry_and_skip(monkeypatch, tmp_path, caplog, success):
    items = [({"id": n, "title": str(n)}, "abcdefghijk") for n in (1, 1, 2, 3, 4, 5, 6, 7)]
    monkeypatch.setattr(magazine, "candidates", lambda *args: items)
    monkeypatch.setattr(magazine.video, "download_trailer", lambda *a, **kw: True)
    tried = []

    def render(item, *args):
        tried.append(item["id"])
        if success and item["id"] == 2:
            return item
        raise ValueError("repeated invitation")

    monkeypatch.setattr(magazine, "render", render)
    result = magazine.build(tmp_path, "story", {}, set(), None)
    assert tried == ([1, 2] if success else [1, 2, 3, 4, 5, 6])
    assert (result == items[2][0]) if success else result is None
    assert "repeated invitation" in caplog.text


def test_morning_uses_separate_story_and_skips_empty_build(tmp_path, monkeypatch):
    monkeypatch.setattr(evening_delivery, "ShortsPublisher", Mock(return_value=Mock(output_root=tmp_path/"shorts")))
    monkeypatch.setattr(evening_delivery, "recommendation_history", AsyncMock(return_value=({}, None)))
    monkeypatch.setattr(evening_delivery, "recent_titles", AsyncMock(return_value=set()))
    monkeypatch.setattr(evening_delivery, "enabled", lambda: True)
    slot = Mock(side_effect=lambda day, mode: tmp_path/mode)
    monkeypatch.setattr(magazine, "slot", slot)
    build = Mock(return_value=None)
    monkeypatch.setattr(magazine, "build", build)
    publisher = Mock(publish_post_by_id=AsyncMock())
    assert asyncio.run(evening_delivery.publish_evening_short(publisher, edition="morning")) is None
    assert slot.call_args_list[0].args[1] == "morning"
    assert all(call.args[1] != "story" for call in slot.call_args_list)
    assert build.call_args.args[1] == "story"
    publisher.publish_post_by_id.assert_not_awaited()
    publisher.session_factory.assert_not_called()
