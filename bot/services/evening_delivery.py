"""Create and deliver a recommendation without giving it premiere metadata."""

import argparse
import asyncio
from collections import Counter
from datetime import date, datetime, timedelta
from itertools import islice
from hashlib import sha256
from html import escape
import json
import logging
import os
from pathlib import Path
import shutil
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
from bot.services import evening_trailer as video, shorts_quality as quality
from bot.services.shorts_writer import enabled
from bot.services.channel import ChannelPublisher
from bot.services.shorts_publisher import ShortsPublisher

logger = logging.getLogger(__name__)
EVENING = "evening_recommendation"


async def recommendation_history(publisher):
    async with publisher.session_factory() as session:
        rows = await session.execute(
            select(ChannelPost.media_type, ChannelPost.tmdb_id, ChannelPost.post_type,
                   ChannelPost.status, ChannelPost.published_at, ChannelPost.air_date)
            .where(ChannelPost.tmdb_id.isnot(None), ChannelPost.post_type.in_((EVENING, "premiere")))
        )
        seen = {"movie": set(), "tv": set()}
        counts = Counter()
        today = date.today()
        for kind, tmdb_id, post_type, status, published, release in rows:
            # A month-old announcement can become a post-release review exactly once.
            if (post_type == "premiere" and status == "published" and published and release
                    and published.date() < release <= today and (today - published.date()).days >= 30):
                continue
            if post_type == "premiere" and status == "generation_failed":
                continue
            if kind in seen:
                seen[kind].add(tmdb_id)
                if post_type == EVENING:
                    counts[kind] += 1
        return seen, ("tv" if counts["tv"] < counts["movie"] else "movie")


def franchise(title):
    return title.casefold().split(":")[0].rstrip(" 0123456789").strip()


def ranked(stream, recent):
    if not enabled():
        yield from stream
        return
    # Bound catalog lookups before paying for any scripts or downloading trailers.
    pool = []
    for item, url in islice(stream, 12):
        genres = {g["id"] for g in item.get("genres", [])}
        if genres & {10762, 10767, 10764, 10763} or franchise(item["title"]) in recent:
            continue
        score = (min(item.get("popularity") or 0, 100) * .15
                 + min(10, len(item.get("overview", "")) / 30)
                 + 2 * (item.get("vote_average") or 0))
        pool.append((score, item, url))
    for _, item, url in sorted(pool, key=lambda row: row[0], reverse=True):
        yield item, url


def prepared_candidate(kind, tmdb_id, path):
    if not ShortsPublisher.validate_short(path):
        raise ValueError("Подготовленный ролик не прошёл проверку.")
    item = video.tmdb(f"{kind}/{tmdb_id}", language="ru-RU")
    release = item.get("first_air_date" if kind == "tv" else "release_date")
    if not release or release > date.today().isoformat():
        raise ValueError("Уже вышедший тайтл не подтверждён.")
    item = {**item, "media_type": kind, "title": item["name" if kind == "tv" else "title"]}
    return item, video.from_tmdb(item), None, path


async def recent_titles(publisher):
    async with publisher.session_factory() as session:
        titles = await session.scalars(select(ChannelPost.title).where(
            ChannelPost.published_at >= date.today() - timedelta(days=7),
            ChannelPost.post_type.in_((EVENING, "premiere"))))
        return {franchise(title) for title in titles if title}


async def publish_evening_short(publisher, prepared=None, *, reserved=None, manual=False, edition=None):
    settings = publisher.settings
    if not (settings.CHANNEL_POSTING_ENABLED and settings.CHANNEL_AUTO_PUBLISH
            and settings.TELEGRAM_CHANNEL_ID and settings.SHORTS_AUTO_PUBLISH and settings.SHORTS_ENABLED):
        return None
    shorts = ShortsPublisher(settings, publisher.bot)
    # Work beside the watched directory so the scanners only see the finished delivery file.
    short_root = shorts.output_root
    with TemporaryDirectory(dir=short_root.parent, prefix="evening-") as directory:
        work = Path(directory)
        seen, _ = await recommendation_history(publisher)
        recent = await recent_titles(publisher) if enabled() else set()
        if not (edition or prepared or reserved):
            edition = "story"
        if edition:
            from . import magazine
            from datetime import datetime
            today = datetime.now(magazine.MSK).date()
            from .shorts_stock import take
            mode = "fresh" if edition == "morning" else edition
            stock = await asyncio.to_thread(take, mode, seen, recent, today)
            if not stock and mode in ("news", "story"):
                stock = await asyncio.to_thread(take, "fresh", seen, recent, today)
            fallback = False
            if stock:
                reserved, data = stock
                fallback = "_fresh" in reserved.parent.name
                logger.info("Используем проверенный запас %s", reserved.name)
            else:
                if not enabled():
                    return None
                data = await asyncio.to_thread(magazine.build, work, mode, seen, recent, today)
                if not data and mode == "news":
                    data = await asyncio.to_thread(magazine.build, work, "fresh", seen, recent, today)
                if not data:
                    stats = seen.get("diagnostics", {})
                    publisher.short_reason = (", ".join(f"{k} — {v}" for k, v in stats.items())
                                              or "нет подходящих кандидатов с доступным трейлером")
                    return None
                if not data or not await asyncio.to_thread(magazine.still_valid, data, today):
                    return None
                reserved = reserved or work
            result = data["item"], data["card"], None, reserved/"video.mp4"
        elif reserved:
            data = json.loads((reserved / ("ready.json" if manual else "approved.json")).read_text())
            if data["type"] != "evening":
                raise ValueError("Unexpected slot type")
            for name in (["video.mp4", "telegram.mp4"] if data["telegram"] else ["video.mp4"]):
                if not await asyncio.to_thread(ShortsPublisher.validate_short, reserved / name):
                    raise ValueError("Invalid reserved export")
            item = data["item"]
            if item["id"] in seen[item["media_type"]]:
                return None
            result = item, data["card"], None, reserved / "video.mp4"
        else:
            result = await asyncio.to_thread(prepared_candidate, *prepared)
        if result is None:
            return None
        item, card, trailer_url, path = result
        kind, tmdb_id = item["media_type"], int(item["id"])
        editions = {card["edition"]} if card.get("edition") else {"news", "story"}
        if not quality.approved(path, kind, tmdb_id, editions=editions):
            logger.error("Рекомендация %s заблокирована до регистрации: неизвестный монтаж", tmdb_id)
            return None
        if reserved and data["telegram"] and not quality.approved(
                reserved / "telegram.mp4", kind, tmdb_id, guide=True, editions=editions):
            logger.error("Рекомендация %s заблокирована: неизвестная версия Telegram", tmdb_id)
            return None
        title = item["title"]
        studio = card["studio"]
        overview = " ".join(item["overview"].split())
        if len(overview) > 440:
            overview = overview[:437].rsplit(" ", 1)[0] + "…"
        rubric = "Сериал на вечер" if kind == "tv" else "Кино на вечер"
        hashtag = "#СериалНаВечер" if kind == "tv" else "#КиноНаВечер"
        if edition in ("news", "morning") and card.get("edition") == "story":
            rubric, hashtag = "Уже вышло", "#Новинки"
        if card.get("edition") == "news":
            rubric, hashtag = "Продолжение", "#Продолжение"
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
                    payload=json.dumps({"overview": overview, "studio": studio,
                                        "edition": card.get("edition")}, ensure_ascii=False),
                )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                logger.info("Рекомендация %s/%s зарегистрирована другим запуском.", kind, tmdb_id)
                return None
        logger.info("Выпуск «%s» #%s: %s", rubric, post.id, title)
        variant = reserved / "telegram.mp4" if reserved and data["telegram"] else work / f"telegram-{tmdb_id}.mp4"
        if variant.is_file():
            await publisher.publish_post_by_id(post.id, prepared_video=path, prepared_telegram=variant)
        else:
            await publisher.publish_post_by_id(post.id, prepared_video=path)
        if not await asyncio.to_thread(quality.approved, path, kind, tmdb_id, editions=editions):
            logger.error("Загрузка в сканеры заблокирована: нет подтверждения режиссёра #%s", post.id)
            return None
        # Season marker zero is reserved for recommendation captions by the two uploaders.
        staged = work / "scanners.mp4"
        await asyncio.to_thread(shutil.copyfile, path, staged)
        short_root.mkdir(parents=True, exist_ok=True)
        if quality.fingerprint(staged) != quality.fingerprint(path):
            return None
        os.replace(staged, short_root / f"{kind}_{tmdb_id}_0_evening_{post.id}.mp4")
        async with publisher.session_factory() as session:
            result = await Repository(session).get_channel_post(post.id)
        if (edition and (fallback or edition in ("news", "morning")) and card.get("edition") == "story"
                and result and result.status == "published"):
            from .shorts_alerts import alert
            from .shorts_stock import count_remaining
            remaining = await count_remaining(publisher.session_factory)
            await alert(publisher.bot, settings, f"Опубликована свежая замена «{title}». В запасе {remaining} роликов.")
        return result


async def publish_one(args):
    settings = Settings.from_env()
    engine = create_db_engine(settings.DATABASE_URL)
    try:
        async with Bot(token=settings.TELEGRAM_BOT_TOKEN,
                       default=DefaultBotProperties(parse_mode=ParseMode.HTML)) as bot:
            publisher = ChannelPublisher(get_session_factory(engine), settings, bot)
            prepared = (args.kind, args.tmdb_id, args.video) if args.video else None
            if args.ready_slot:
                slot = Path("/app/output/.shorts-slots") / args.ready_slot
                post = await publish_evening_short(publisher, reserved=slot, manual=True)
            else:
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
    parser.add_argument("--ready-slot", type=lambda value: datetime.strptime(
        value, "%Y%m%d-%H%M").strftime("%Y%m%d-%H%M"))
    args = parser.parse_args()
    if args.ready_slot and any((args.kind, args.tmdb_id, args.video)):
        parser.error("Specify only the ready slot")
    if any((args.kind, args.tmdb_id, args.video)) and not all((args.kind, args.tmdb_id, args.video)):
        parser.error("--kind, --tmdb-id and --video must be given together")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(publish_one(args))
