import asyncio
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from bot.config import Settings, _instagram_dm_token
from bot.services import instagram_comment_replies as replies
from bot.services.instagram_publisher import BOT_COMMENT_CTA, with_bot_comment_cta


@pytest.mark.parametrize("text,expected", [
    (" БОТ ", True), ("«Бот»!", True), ("бот?", True),
    ("где бот?", False), ("боты", False), ("робот", False), ("", False),
])
def test_comment_keyword(text, expected):
    assert replies.is_bot_request(text) is expected


def settings(enabled):
    return Settings(TELEGRAM_BOT_TOKEN="test", TMDB_API_KEY="test", BOT_USERNAME="kinojdun_bot",
                    INSTAGRAM_DM_ENABLED=enabled, INSTAGRAM_DM_PAGE_ID="100", INSTAGRAM_DM_PAGE_TOKEN="test")


def test_cta_is_added_only_when_enabled():
    assert with_bot_comment_cta("Карусель", settings(False)) == "Карусель"
    caption = with_bot_comment_cta("Описание", settings(True))
    assert caption.endswith(BOT_COMMENT_CTA)
    assert with_bot_comment_cta(caption, settings(True)) == caption


def test_secure_token_file_takes_precedence(tmp_path, monkeypatch):
    token_file = tmp_path / "secret"
    token_file.write_text("from-file\n", encoding="utf-8")
    monkeypatch.setenv("INSTAGRAM_DM_PAGE_TOKEN", "old-token")
    monkeypatch.setenv("INSTAGRAM_DM_PAGE_TOKEN_FILE", str(token_file))
    assert _instagram_dm_token() == "from-file"
    monkeypatch.setenv("INSTAGRAM_DM_PAGE_TOKEN_FILE", str(tmp_path / "missing"))
    assert _instagram_dm_token() == ""


def test_scan_replies_once_to_opted_in_post_and_reel():
    now = datetime.now(timezone.utc).isoformat()
    publisher = SimpleNamespace(api_version="v21.0", ig_user_id="1")
    sent = []

    def response(data):
        async def get_json(**kwargs):
            return data
        return SimpleNamespace(ok=True, json=get_json)

    class Session:
        @asynccontextmanager
        async def get(self, url, **kwargs):
            assert kwargs["headers"]["Authorization"] == "Bearer test"
            if url.endswith("/1"):
                data = {"username": "kinojdun"}
            elif url.endswith("/media"):
                data = {"data": [
                    {"id": "10", "media_type": "CAROUSEL_ALBUM", "caption": BOT_COMMENT_CTA, "comments_count": 2},
                    {"id": "11", "media_type": "VIDEO", "caption": BOT_COMMENT_CTA, "comments_count": 2},
                    {"id": "12", "media_type": "IMAGE", "caption": "Старый пост", "comments_count": 1},
                ]}
            else:
                assert "/12/" not in url
                media_id = url.split("/")[-2]
                data = {"data": [
                    {"id": media_id + "1", "timestamp": now, "username": "viewer", "text": "БОТ"},
                    {"id": media_id + "2", "timestamp": now, "username": "kinojdun", "text": "БОТ"},
                    {"id": media_id + "3", "timestamp": "2025-01-01T00:00:00Z", "username": "viewer", "text": "БОТ"},
                ]}
            yield response(data)

        @asynccontextmanager
        async def post(self, url, **kwargs):
            assert url.endswith("/100/messages")
            payload = kwargs["json"]
            assert "https://t.me/kinojdun_bot?start=ig_comment" in payload["message"]["text"]
            sent.append(payload["recipient"]["comment_id"])
            yield response({"message_id": "confirmed"})

    with sqlite3.connect(":memory:") as conn:
        state = replies.ReplyState(conn, "1")
        for _ in range(2):
            asyncio.run(replies.scan_comments(Session(), publisher, settings(True), state))
    assert sent == ["101", "111"]
