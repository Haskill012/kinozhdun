"""Create and deliver a recommendation without giving it premiere metadata."""

import argparse
import asyncio
from collections import Counter
from datetime import date
from hashlib import sha256
from html import escape
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from bot.config import Settings
from bot.db.engine import create_db_engine, get_session_factory
from bot.db.models import ChannelPost
from bot.db.repositories import Repository
from bot.services import evening_trailer as video
from bot.services.channel import ChannelPublisher
from bot.services.shorts_publisher import ShortsPublisher
from shared.audience import is_readable_title

logger = logging.getLogger(__name__)
EVENING = "evening_recommendation"


async def recommendation_history(publisher):
    async with publisher.session_factory() as session:
        rows = await session.execute(
            select(ChannelPost.media_type, ChannelPost.tmdb_id, ChannelPost.post_type)
            .where(ChannelPost.tmdb_id.isnot(None), ChannelPost.post_type.in_((EVENING, "premiere")))
        )
        seen = {"movie": set(), "tv": set()}
        counts = Counter()
        for kind, tmdb_id, post_type in rows:
            if kind in seen:
                seen[kind].add(tmdb_id)
                if post_type == EVENING:
                    counts[kind] += 1
        return seen, ("tv" if counts["tv"] < counts["movie"] else "movie")


def render_candidate(work, seen, prefer):
    kinds = ("tv", "movie") if prefer == "tv" else ("movie", "tv")
    for kind in kinds:
        for item, url in video.automatic_candidates(work, kind, seen[kind]):
            if not is_readable_title(item["title"]):
                continue
            try:
                card = video.from_tmdb(item)
            except (ValueError, StopIteration):
                continue
            trailer = work / (url[-11:] + ".mp4")
            if not video.download_trailer(url, trailer):
                continue
            target = work / "recommendation.mp4"
            try:
                video.render(card, trailer, target, None)
            except (ValueError, subprocess.SubprocessError) as error:
                logger.warning("Пропущен трейлер TMDB %s/%s (%s).", kind, item["id"], type(error).__name__)
                continue
            return item, card, url, target
    return None


def prepared_candidate(kind, tmdb_id, path):
    item = video.tmdb(f"{kind}/{tmdb_id}", language="ru-RU")
    window = video.recommendation_date_window(kind, date.today())
    if not video.is_recent_recommendation(kind, item, window):
        logger.info("Пропущена подготовленная рекомендация TMDB %s/%s: дата вне окна.", kind, tmdb_id)
        return None
    if not ShortsPublisher.validate_short(path):
        raise ValueError("Подготовленный ролик не прошёл проверку.")
    item = {**item, "media_type": kind, "title": item["name" if kind == "tv" else "title"]}
    return item, video.from_tmdb(item), None, path


async def publish_evening_short(publisher, prepared=None):
    settings = publisher.settings
    if not (settings.CHANNEL_POSTING_ENABLED and settings.CHANNEL_AUTO_PUBLISH
            and settings.TELEGRAM_CHANNEL_ID and settings.SHORTS_AUTO_PUBLISH and settings.SHORTS_ENABLED):
        return None
    shorts = ShortsPublisher(settings, publisher.bot)
    # Work beside the watched directory so the scanners only see the finished delivery file.
    short_root = shorts.output_root
    with TemporaryDirectory(dir=short_root.parent, prefix="evening-") as directory:
        work = Path(directory)
        seen, prefer = await recommendation_history(publisher)
        result = (await asyncio.to_thread(prepared_candidate, *prepared) if prepared else
                  await asyncio.to_thread(render_candidate, work, seen, prefer))
        if result is None:
            return None
        item, card, trailer_url, path = result
        kind, tmdb_id = item["media_type"], int(item["id"])
        title = item["title"]
        studio = card["studio"]
        overview = " ".join(item["overview"].split())
        if len(overview) > 440:
            overview = overview[:437].rsplit(" ", 1)[0] + "…"
        rubric = "Сериал на вечер" if kind == "tv" else "Кино на вечер"
        hashtag = "#СериалНаВечер" if kind == "tv" else "#КиноНаВечер"
        post_text = (f"🍿 <b>{rubric}: {escape(title)}</b>\n"
                     f"{'Сериал' if kind == 'tv' else 'Фильм'} · {escape(studio)}\n\n"
                     f"{escape(overview)}\n\n{hashtag} #КиноЖдун")
        identity = sha256(f"{EVENING}:{kind}:{tmdb_id}".encode()).hexdigest()
        async with publisher.session_factory() as session:
            repo = Repository(session)
            if await repo.get_channel_post_by_hash(identity):
                logger.info("Рекомендация %s/%s уже зарегистрирована.", kind, tmdb_id)
                return None
            try:
                post = await repo.create_channel_post(
                    title=title, content_hash=identity, post_type=EVENING, event_type=EVENING,
                    media_type=kind, tmdb_id=tmdb_id, network=studio, trailer_url=trailer_url,
                    poster_path=item.get("poster_path"), status="pending", post_text=post_text,
                    payload=json.dumps({"overview": overview, "studio": studio}, ensure_ascii=False),
                )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                logger.info("Рекомендация %s/%s зарегистрирована другим запуском.", kind, tmdb_id)
                return None
        logger.info("Выпуск «%s» #%s: %s", rubric, post.id, title)
        await publisher.publish_post_by_id(post.id, prepared_video=path)
        # Season marker zero is reserved for recommendation captions by the two uploaders.
        staged = work / "scanners.mp4"
        await asyncio.to_thread(shutil.copyfile, path, staged)
        short_root.mkdir(parents=True, exist_ok=True)
        os.replace(staged, short_root / f"{kind}_{tmdb_id}_0_evening_{post.id}.mp4")
        async with publisher.session_factory() as session:
            return await Repository(session).get_channel_post(post.id)


async def publish_one(args):
    settings = Settings.from_env()
    engine = create_db_engine(settings.DATABASE_URL)
    try:
        async with Bot(token=settings.TELEGRAM_BOT_TOKEN,
                       default=DefaultBotProperties(parse_mode=ParseMode.HTML)) as bot:
            publisher = ChannelPublisher(get_session_factory(engine), settings, bot)
            prepared = (args.kind, args.tmdb_id, args.video) if args.video else None
            post = await publish_evening_short(publisher, prepared)
            if not post:
                raise SystemExit("Новая рекомендация не опубликована.")
            print(f"#{post.id} {post.title}: {post.status}, Telegram {post.telegram_message_id}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("tv", "movie"))
    parser.add_argument("--tmdb-id", type=int)
    parser.add_argument("--video", type=Path)
    args = parser.parse_args()
    if any((args.kind, args.tmdb_id, args.video)) and not all((args.kind, args.tmdb_id, args.video)):
        parser.error("--kind, --tmdb-id and --video must be given together")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(publish_one(args))
