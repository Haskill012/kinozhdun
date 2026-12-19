"""Проводка рубрики «Трейлеры с субтитрами»: очередь модерации и публикация.

Конвейер ролика живёт в trailer_subtitles.py; здесь — подготовка поста в
channel_posts (status=pending), уведомление админу и публикация видео в
Telegram-канал после одобрения (или по флагу --now для внеочередного поста).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import logging
import os
import subprocess
from pathlib import Path

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from bot.services.trailer_subtitles import ROOT, Journal, build, discover_candidates

logger = logging.getLogger(__name__)

OUTPUT_ROOT = ROOT / "output" / "trailer-subtitles"


def enabled() -> bool:
    return os.getenv("TRAILER_SUBTITLES_ENABLED", "false").strip().lower() in ("true", "1", "yes")


def daily_limit() -> int:
    try:
        return max(1, int(os.getenv("TRAILER_SUBTITLES_LIMIT", "1")))
    except ValueError:
        return 1


def site_url(report: dict) -> str:
    base = os.getenv("SITE_BASE_URL", "https://kinojdun.ru").rstrip("/")
    return f"{base}/title/{report['media_type']}/{report['tmdb_id']}?from=trailer"


def caption(report: dict) -> str:
    title = html.escape(report.get("title") or "")
    link = site_url(report)
    return (f"🎬 <b>{title}</b> — новый трейлер с русскими субтитрами\n\n"
            f"Официальный трейлер с переводом диалогов и надписей на экране.\n"
            f"🔗 Карточка на сайте: {link}\n\n"
            f"#трейлер #кинождун #кино")


def content_hash_for(youtube_key: str) -> str:
    return hashlib.sha256(f"trailer_subtitles:{youtube_key}".encode()).hexdigest()


def _payload(report: dict) -> str:
    return json.dumps({"report": report}, ensure_ascii=False)


async def prepare_trailer_posts(session_factory, settings, bot: Bot | None = None,
                                limit: int | None = None) -> list[int]:
    """Найти новые трейлеры, собрать ролики и положить посты в /queue (pending)."""
    from bot.db.repositories import Repository
    from bot.services.channel import ChannelPublisher

    if not enabled():
        return []
    limit = daily_limit() if limit is None else limit
    out = OUTPUT_ROOT
    out.mkdir(parents=True, exist_ok=True)
    journal = Journal(out)
    seen = journal.seen()
    days = int(os.getenv("TRAILER_SUBTITLES_DAYS", "3") or 3)
    source = os.getenv("SHORTS_YOUTUBE_SOURCE", "")

    items = await asyncio.to_thread(lambda: list(discover_candidates(seen, days)))
    created: list[int] = []
    for item in items:
        if len(created) >= limit:
            break
        meta, trailer = item["detail"], item["trailer"]
        if trailer["key"] in seen:
            continue
        print(f"trailer: {meta['media_type']} #{meta['tmdb_id']} {meta['title']} — {trailer['url']}", flush=True)
        report = await asyncio.to_thread(build, item, out, source=source)
        if not report:
            continue
        journal.record(report)
        seen.add(trailer["key"])
        video_path = Path(report["video"])
        if not video_path.is_absolute():
            video_path = (ROOT / video_path).resolve()
        report["video_path"] = str(video_path)

        async with session_factory() as session:
            repo = Repository(session)
            existing = await repo.get_channel_post_by_hash(content_hash_for(trailer["key"]))
            if existing:
                logger.info("Trailer post already exists for %s", trailer["key"])
                continue
            post = await repo.create_channel_post(
                title=meta["title"],
                content_hash=content_hash_for(trailer["key"]),
                event_type="trailer",
                tmdb_id=meta["tmdb_id"],
                media_type=meta["media_type"],
                post_type="trailer_subtitles",
                post_text=caption(report),
                trailer_url=trailer["url"],
                payload=_payload(report),
                status="pending",
                source="tmdb",
                credibility="confirmed",
            )
            await session.commit()
            post_id = post.id
        created.append(post_id)
        print(f"trailer post queued: #{post_id}", flush=True)
        if bot is not None:
            try:
                await ChannelPublisher(session_factory, settings, bot).notify_admins_pending(post)
            except Exception as error:
                logger.warning("trailer notify failed: %s", error)
    return created


async def publish_trailer_post(post_id: int, session_factory, settings, bot: Bot) -> bool:
    """Публикация трейлера в Telegram-канал (видео + подпись) и отметка post published."""
    from bot.db.repositories import Repository

    async with session_factory() as session:
        repo = Repository(session)
        post = await repo.get_channel_post(post_id)
        if not post:
            return False
        if post.status == "published":
            return True
        payload = json.loads(post.payload or "{}")
        report = payload.get("report") or {}
        video_path = Path(report.get("video_path") or "")
        if not video_path.is_file():
            logger.error("trailer post #%s: video missing %s", post_id, video_path)
            return False
        caption_text = post.post_text or ""
        link = site_url(report)

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎬 Карточка на сайте", url=link)
    ]])
    from bot.services.trailer_subtitles import encoder

    send_path = video_path
    max_bytes = 49 * 1024 * 1024
    if send_path.stat().st_size > max_bytes:
        small = send_path.with_name(send_path.stem + "-telegram.mp4")
        if not small.is_file() or small.stat().st_size > max_bytes:
            subprocess.run(
                [encoder(), "-nostdin", "-loglevel", "error", "-y", "-i", str(send_path),
                 "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(small)],
                check=True, timeout=900)
        send_path = small
    width = height = None
    resolution = str(report.get("resolution", ""))
    if "x" in resolution:
        try:
            width, height = map(int, resolution.split("x", 1))
        except ValueError:
            width = height = None

    message = await bot.send_video(
        chat_id=settings.TELEGRAM_CHANNEL_ID,
        video=FSInputFile(str(send_path)),
        caption=caption_text,
        parse_mode=ParseMode.HTML,
        supports_streaming=True,
        width=width,
        height=height,
        reply_markup=kb,
        request_timeout=900,
    )
    async with session_factory() as session:
        repo = Repository(session)
        await repo.mark_channel_post_published(post_id, message.message_id)
        await session.commit()
    logger.info("Trailer post #%s published to Telegram (%s).", post_id, message.message_id)
    return True


async def trailer_subtitles_job(bot: Bot, session_factory, settings) -> None:
    """Джоб планировщика: подготовить ролики и поставить посты в очередь модерации."""
    if not enabled():
        return
    try:
        created = await prepare_trailer_posts(session_factory, settings, bot)
        logger.info("Trailer subtitles: queued posts %s", created)
    except Exception as error:  # noqa: BLE001 — джоб не должен ронять планировщик
        logger.error("Ошибка подготовки трейлеров с субтитрами: %s", error, exc_info=True)


async def _out_of_schedule(limit: int | None) -> None:
    """Внеочередной запуск: собрать ролик(и) и сразу опубликовать в канал."""
    from bot.config import Settings
    from bot.db.engine import create_db_engine, get_session_factory
    from bot.db.repositories import Repository

    settings = Settings.from_env()
    engine = create_db_engine(settings.DATABASE_URL)
    session_factory = get_session_factory(engine)
    bot = Bot(token=settings.TELEGRAM_BOT_TOKEN)
    try:
        if limit is not None:
            os.environ["TRAILER_SUBTITLES_LIMIT"] = str(limit)
        os.environ["TRAILER_SUBTITLES_ENABLED"] = "true"
        created = await prepare_trailer_posts(session_factory, settings, None,
                                              limit=limit)
        async with session_factory() as session:
            repo = Repository(session)
            pending = [p for p in await repo.get_pending_channel_posts()
                       if p.post_type == "trailer_subtitles"]
        for post in pending:
            ok = await publish_trailer_post(post.id, session_factory, settings, bot)
            print(f"published #{post.id}: {ok}", flush=True)
    finally:
        await bot.session.close()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--now", action="store_true",
                        help="внеочередной запуск: собрать и сразу опубликовать")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--post-id", type=int, default=None,
                        help="опубликовать конкретный пост из очереди")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.post_id is not None:
        from bot.config import Settings
        from bot.db.engine import create_db_engine, get_session_factory

        async def _run():
            settings = Settings.from_env()
            engine = create_db_engine(settings.DATABASE_URL)
            session_factory = get_session_factory(engine)
            bot = Bot(token=settings.TELEGRAM_BOT_TOKEN)
            try:
                ok = await publish_trailer_post(args.post_id, session_factory, settings, bot)
                print(f"published #{args.post_id}: {ok}", flush=True)
            finally:
                await bot.session.close()
                await engine.dispose()

        asyncio.run(_run())
        return
    if args.now:
        asyncio.run(_out_of_schedule(args.limit))
        return
    parser.print_help()


if __name__ == "__main__":
    main()
