"""Send one Instagram private reply for an explicit БОТ comment."""

import logging
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import aiohttp

from bot.services.instagram_publisher import (
    BOT_COMMENT_CTA,
    InstagramPublisher,
    _load_effective_token,
    _state_db_path,
    comment_replies_configured,
)

logger = logging.getLogger(__name__)


def is_bot_request(text: str) -> bool:
    return bool(re.fullmatch(r"[«„“\"']?бот[»“”\"']?[.!?…]*", text.strip().casefold()))


def eligible_comment(comment: dict, owner: str, cutoff: datetime) -> bool:
    author = comment.get("username") or (comment.get("from") or {}).get("username") or ""
    if (comment.get("hidden") or not author or author.casefold() == owner.casefold()
            or not str(comment.get("id", "")).isdigit()
            or not is_bot_request(comment.get("text") or "")):
        return False
    try:
        created = datetime.fromisoformat(comment.get("timestamp") or "")
    except ValueError:
        return False
    return created.tzinfo is not None and created > cutoff


class ReplyState:
    def __init__(self, conn: sqlite3.Connection, account: str):
        self.conn = conn
        self.account = account
        with conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS instagram_comment_replies (
                account TEXT NOT NULL, comment_id TEXT NOT NULL,
                status TEXT NOT NULL, claimed_at TEXT NOT NULL,
                PRIMARY KEY (account, comment_id)
            )""")
            conn.execute("DELETE FROM instagram_comment_replies WHERE claimed_at < ?",
                         ((datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),))

    def claim(self, comment_id: str) -> bool:
        with self.conn:
            result = self.conn.execute(
                "INSERT OR IGNORE INTO instagram_comment_replies VALUES (?, ?, 'claimed', ?)",
                (self.account, comment_id, datetime.now(timezone.utc).isoformat()),
            )
            return result.rowcount == 1

    def finish(self, comment_id: str, status: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE instagram_comment_replies SET status = ? WHERE account = ? AND comment_id = ?",
                              (status, self.account, comment_id))

    def release(self, comment_id: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM instagram_comment_replies WHERE account = ? AND comment_id = ?",
                              (self.account, comment_id))


async def scan_comments(session, publisher, settings, state):
    version = publisher.api_version
    token = _load_effective_token(publisher.env_token)
    base = f"{publisher._api_host(token)}/{version}"
    account = publisher.ig_user_id
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    bot = quote(settings.BOT_USERNAME.lstrip("@"), safe="")
    message = f"Вот ссылка на бота КиноЖдуна для уведомлений о премьерах: https://t.me/{bot}?start=ig_comment"

    async def read(path, **params):
        async with session.get(f"{base}/{path}", params=params,
                               headers={"Authorization": f"Bearer {token}"}, allow_redirects=False) as response:
            data = await response.json(content_type=None)
            if not response.ok or data.get("error"):
                code = (data.get("error") or {}).get("code")
                raise RuntimeError(f"Instagram comment read: HTTP {response.status}, code={code}")
            return data

    async def records(path, **params):
        while True:
            data = await read(path, **params)
            for item in data.get("data", []):
                yield item
            paging = data.get("paging") or {}
            after = (paging.get("cursors") or {}).get("after")
            if not paging.get("next") or not after or after == params.get("after"):
                return
            params["after"] = after

    owner = (await read(account, fields="username")).get("username")
    if not owner:
        raise RuntimeError("Instagram comment replies could not verify the account username")
    sent = 0
    async for post in records(f"{account}/media", fields="id,caption,media_type,comments_count", limit=50):
        if (post.get("media_type") not in {"IMAGE", "CAROUSEL_ALBUM", "VIDEO"}
                or BOT_COMMENT_CTA not in (post.get("caption") or "")
                or post.get("comments_count") == 0):
            continue
        async for comment in records(f"{post['id']}/comments", fields="id,text,timestamp,username,hidden", limit=50):
            if not eligible_comment(comment, owner, cutoff):
                continue
            comment_id = str(comment["id"])
            if not state.claim(comment_id):
                continue
            url = f"https://graph.facebook.com/{version}/{settings.INSTAGRAM_DM_PAGE_ID}/messages"
            payload = {"recipient": {"comment_id": comment_id}, "message": {"text": message}}
            headers = {"Authorization": f"Bearer {settings.INSTAGRAM_DM_PAGE_TOKEN}"}
            # A transport failure leaves the claim in place because Meta may have sent the reply.
            async with session.post(url, json=payload, headers=headers, allow_redirects=False) as response:
                data = await response.json(content_type=None)
                if response.ok and data.get("message_id"):
                    state.finish(comment_id, "sent")
                    sent += 1
                    continue
                error = data.get("error") or {}
                code = error.get("code")
                if code in (4, 10, 17, 190, 200, 613) or response.status == 429 or error.get("is_transient"):
                    state.release(comment_id)
                    raise RuntimeError(f"Instagram private reply unavailable: HTTP {response.status}, code={code}")
                state.finish(comment_id, "unconfirmed" if response.ok else "rejected")
                logger.warning("Instagram private reply not confirmed: HTTP %s, code=%s, subcode=%s",
                               response.status, code, error.get("error_subcode"))
    if sent:
        logger.info("Instagram bot links sent in private replies: %d", sent)


async def instagram_comment_replies_job(settings):
    publisher = InstagramPublisher(settings)
    if not publisher.is_configured() or not comment_replies_configured(settings):
        return
    with closing(sqlite3.connect(_state_db_path())) as conn:
        state = ReplyState(conn, publisher.ig_user_id)
        try:
            async with aiohttp.ClientSession(connector=publisher._connector(),
                                             timeout=aiohttp.ClientTimeout(total=20)) as session:
                await scan_comments(session, publisher, settings, state)
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            logger.warning("Instagram private replies interrupted: %s", type(error).__name__)
