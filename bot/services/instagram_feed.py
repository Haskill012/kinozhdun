"""Scheduled poster and weekly premiere posts for the Instagram feed."""

import asyncio
import io
import logging
import re
import secrets
from datetime import timedelta
from pathlib import Path

import aiohttp
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from bot.db.repositories import Repository
from bot.services.channel import ChannelPublisher
from bot.services.instagram_publisher import InstagramPublisher, _cleanup_old_reels, _data_dir
from bot.services.social_editorial import clean_text, moscow_today
from bot.utils.formatting import format_date_ru

logger = logging.getLogger(__name__)
FONTS = Path(__file__).resolve().parents[1] / "assets" / "fonts"
POSTER_PATH = re.compile(r"/[A-Za-z0-9]+\.jpg")
TMDB_IMAGES = "https://image.tmdb.org/t/p/w780"


def synopsis_excerpt(raw: str | None, weekly: bool) -> str:
    text = clean_text(raw, 1200)
    sentences = re.split(r"(?<=[.!?…])\s+(?=[«„“А-ЯЁA-Z0-9])", text)
    excerpt = " ".join(sentences[:1 if weekly else 2])
    return clean_text(excerpt, 220 if weekly else 420)


def frame_urls(backdrops: list[dict], poster: str) -> list[str]:
    paths = dict.fromkeys(
        image["file_path"] for image in backdrops
        if POSTER_PATH.fullmatch(image.get("file_path") or "")
        and image["file_path"] != poster
        and not image.get("iso_639_1")
        and (image.get("width") or 0) >= 780
        and 1.55 <= (image.get("aspect_ratio") or 0) <= 1.91
    )
    return [TMDB_IMAGES + path for path in list(paths)[:3]]


def render_card(source: bytes, title: str, subtitle: str, output: Path) -> None:
    with Image.open(io.BytesIO(source)) as original:
        poster = original.convert("RGB")
    background = ImageOps.fit(poster, (1080, 1350)).filter(ImageFilter.GaussianBlur(42))
    background = Image.blend(background, Image.new("RGB", background.size, "#100e17"), 0.78)
    preview = ImageOps.contain(poster, (930, 945))
    background.paste(preview, ((1080 - preview.width) // 2, 91 + (945 - preview.height) // 2))
    draw = ImageDraw.Draw(background)
    small = ImageFont.truetype(str(FONTS / "arialbd.ttf"), 34)
    draw.text((60, 29), "КИНОЖДУН", font=small, fill="#ffca62")
    font = ImageFont.truetype(str(FONTS / "arialbd.ttf"), 61)
    lines = []
    line = ""
    for word in clean_text(title, 160).split():
        candidate = f"{line} {word}".strip()
        if line and font.getlength(candidate) > 960:
            lines.append(line)
            line = word
        else:
            line = candidate
    if line:
        lines.append(line)
    visible = lines[:3]
    if len(lines) > 3:
        visible[2] += "…"
    for index, line in enumerate(visible):
        while font.getlength(line) > 960:
            line = line.rstrip("…")[:-1] + "…"
        draw.text((60, 1039 + index * 68), line, font=font, fill="white")
    draw.text((60, 1274), subtitle, font=small, fill="#ffca62")
    background.save(output, format="JPEG", quality=89, optimize=True)


async def candidates(bot, session_factory, settings, tmdb, start, end):
    async with session_factory() as session:
        tracked = await Repository(session).get_items_releasing_between(start, end)
        raw = []
        for item in tracked:
            released = item.next_air_date or item.custom_date
            if not released:
                continue
            raw.append(dict(title=item.title, media_type=item.media_type, tmdb_id=item.tmdb_id,
                            tag="фильм" if item.media_type == "movie" else "сериал",
                            date_str=format_date_ru(released), release_date=released.isoformat(),
                            poster_path=item.poster_path))

    editor = ChannelPublisher(session_factory, settings, bot, tmdb_client=tmdb)
    if tmdb:
        movies, series = await asyncio.gather(
            tmdb.discover_upcoming_movies(start, end), tmdb.discover_upcoming_tv(start, end)
        )
        discovery = []
        for media, results in (("movie", movies), ("tv", series)):
            for item in results:
                if item.get("id") and item.get("poster_path"):
                    discovery.append(dict(title=item.get("title") or item.get("name"),
                                          media_type=media, tmdb_id=item["id"],
                                          tag="фильм" if media == "movie" else "сериал",
                                          poster_path=item["poster_path"],
                                          popularity=item.get("popularity") or 0))
        raw.extend(sorted(discovery, key=lambda item: item["popularity"], reverse=True))
    unique = {}
    for item in raw:
        key = item["media_type"], item["tmdb_id"]
        if key not in unique or not unique[key].get("poster_path"):
            unique[key] = item
    # The shared editorial filter returns at most five entries per call.
    batch = list(unique.values())
    for offset in range(0, len(batch), 5):
        for item in await editor.enrich_digest_items(batch[offset:offset + 5], start, end):
            if POSTER_PATH.fullmatch(item.get("poster_path") or ""):
                yield item


async def instagram_feed_job(bot, session_factory, settings, tmdb_client, weekly: bool):
    publisher = InstagramPublisher(settings)
    if not publisher.is_configured():
        logger.warning("Instagram feed: publishing credentials are unavailable")
        return
    today = moscow_today()
    slot = f"{today.isoformat()}:{'weekly' if weekly else 'poster'}"
    state = publisher.feed_state(slot)
    if state:
        if not state[2]:
            await publisher.publish_feed(slot, [], "")
        return
    if tmdb_client is None:
        logger.warning("Instagram feed: TMDB is unavailable for synopses and frames")
        return

    needed = 5 if weekly else 1
    end = today + timedelta(days=6)
    used = set() if weekly else publisher.used_feed_items((today - timedelta(days=14)).isoformat())
    prefer_tmdb = settings.INSTAGRAM_FEED_USE_TMDB_IMAGES
    image_dir = _data_dir() / "instagram_feed_tmp"
    image_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_reels(image_dir, max_age_sec=86400, pattern="*.jpg")
    base = settings.SITE_BASE_URL.rstrip("/")
    prefix = f"{settings.TMDB_IMAGE_BASE_URL.rstrip('/')}/"
    items, urls = [], []
    frames = []
    item_key = ""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        async for item in candidates(bot, session_factory, settings, tmdb_client, today, end):
            item_key = f"{item['media_type']}:{item['tmdb_id']}"
            if item_key in used:
                continue
            media, ident = item["media_type"], item["tmdb_id"]
            details = await (tmdb_client.get_movie_details(ident) if media == "movie"
                             else tmdb_client.get_tv_details(ident))
            synopsis = synopsis_excerpt(details.get("overview"), weekly)
            if not synopsis:
                continue
            if not weekly:
                frames = frame_urls(await tmdb_client.get_title_backdrops(media, ident), item["poster_path"])
                if len(frames) < 2:
                    continue
            tag = clean_text(item["tag"], 60)
            subtitle = f"{tag.capitalize()} · {item['date_str']}"
            url = TMDB_IMAGES + item["poster_path"]
            if not prefer_tmdb:
                name = f"{secrets.token_hex(16)}.jpg"
                try:
                    async with session.get(prefix + item["poster_path"].lstrip("/")) as response:
                        response.raise_for_status()
                        data = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            data.extend(chunk)
                            if len(data) > 8 * 1024 * 1024:
                                raise ValueError("poster is too large")
                    await asyncio.to_thread(render_card, bytes(data), item["title"], subtitle, image_dir / name)
                except (aiohttp.ClientError, TimeoutError, ValueError, OSError):
                    logger.warning("Instagram feed: could not prepare poster for %s", item_key)
                    continue
                url = f"{base}/media/instagram-feed/{name}"
            title = clean_text(item["title"], 85 if weekly else 160)
            label = f"«{title}» — {subtitle}"
            items.append(f"{label}\n{synopsis}")
            urls.append(url)
            if len(urls) == needed:
                break
    if len(urls) < needed:
        logger.info("Instagram feed: %s has %s of %s available premieres", slot, len(urls), needed)
        return
    heading = (
        f"5 премьер недели · {format_date_ru(today)} — {format_date_ru(end)}"
        if weekly else ""
    )
    caption = "\n\n".join(filter(None, (heading, *items, "Даты и материалы — TMDB.",
                                          "#КиноЖдун #Премьеры #Кино #Сериалы")))
    await publisher.publish_feed(slot, urls + frames, caption, "" if weekly else item_key)
