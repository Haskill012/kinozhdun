"""Проводка рубрики «Трейлеры с субтитрами»: очередь модерации и публикация.

Конвейер ролика живёт в trailer_subtitles.py; здесь — подготовка поста в
channel_posts (status=pending), уведомление админу и публикация видео в
Telegram-канал после одобрения (или по флагу --now для внеочередного поста).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import html
import json
import logging
import os
import secrets
import subprocess
import time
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
    hook = html.escape(str(report.get("caption_hook") or "").strip())
    parts = [f"🔥 <b>{title}</b> — уже с русскими субтитрами"]
    if hook:
        parts.append(hook)
    parts.append(f"🎬 Смотреть трейлер: {link}")
    parts.append("#трейлер #кинождун #кино")
    return "\n\n".join(parts)


def content_hash_for(youtube_key: str) -> str:
    return hashlib.sha256(f"trailer_subtitles:{youtube_key}".encode()).hexdigest()


def _vk_plain_caption(report: dict) -> str:
    """Текст для стены VK (без HTML-разметки)."""
    title = report.get("title") or "Трейлер"
    hook = str(report.get("caption_hook") or "").strip()
    parts = [f"🔥 {title} — уже с русскими субтитрами"]
    if hook:
        parts.append(hook)
    parts.append(f"🎬 Смотреть трейлер: {site_url(report)}")
    parts.append("#трейлер #кинождун #кино")
    return "\n\n".join(parts)


def trailer_hook(report: dict) -> str:
    """Короткое живое описание к посту о трейлере (DeepSeek, по смыслу сюжета)."""
    from bot.services.shorts_writer import api_key as deepseek_api_key
    from bot.services.youtube_scene import request

    key = deepseek_api_key()
    if not key:
        return ""
    prompt = (
        "Ты — автор Telegram-канала «КиноЖдун» о кино. Напиши короткое описание к посту "
        "о новом трейлере: 1–2 предложения, не больше 220 знаков.\n"
        "Правила:\n"
        "• Пиши живо и по-человечески, как совет другу: без канцелярита и штампов.\n"
        "• Зацепи зрителя: интрига, вопрос или самый яркий факт из сюжета / состава / студии.\n"
        "• Не пересказывай сюжет целиком, без спойлеров. Только факты из данных — "
        "ничего не выдумывай.\n"
        "• Не пиши технические фразы вроде «официальный трейлер», не упоминай перевод, "
        "субтитры и надписи на экране.\n"
        "• Не начинай с названия фильма — оно уже в заголовке. Без эмодзи, хештегов и мата.\n"
        "Если данных мало — напиши короткий интригующий вопрос без выдуманных подробностей.\n"
        "Ответ строго JSON: {\"hook\": \"...\"}."
    )
    body = {
        "model": os.getenv("TRAILER_SUBTITLE_MODEL", "deepseek-flash"),
        "thinking": {"type": "disabled"},
        "temperature": 0.7,
        "max_tokens": 500,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps({
                "title": report.get("title") or "",
                "original_title": report.get("original_title") or "",
                "overview": (report.get("overview") or "")[:1200],
                "genres": report.get("genres") or [],
                "studio": report.get("studio") or "",
                "cast": report.get("cast") or [],
                "context": report.get("context_brief") or "",
            }, ensure_ascii=False)},
        ],
    }
    try:
        raw = request("https://api.deepseek.com/chat/completions", "Bearer " + key, body)
        data = json.loads(json.loads(raw)["choices"][0]["message"]["content"])
        hook = str(data.get("hook") or "").strip()
    except Exception as error:
        logger.warning("trailer hook failed: %s", error)
        return ""
    if not hook or len(hook) > 300:
        return ""
    return hook.replace("\n", " ").strip()


VK_ID_AUTH_URL = "https://id.vk.ru/authorize"
VK_ID_TOKEN_URL = "https://id.vk.ru/oauth2/auth"
VK_ID_REDIRECT_URI = "https://oauth.vk.com/blank.html"
VK_ID_SCOPES = "video,wall,photos"


def _vk_client_id() -> str:
    return os.getenv("VK_ID_CLIENT_ID", "54807565").strip()


def _vk_token_path() -> Path:
    return Path(os.getenv("VK_USER_TOKEN_FILE", str(ROOT / "data" / "vk_user_tokens.json")))


def _vk_pending_path() -> Path:
    return _vk_token_path().with_name("vk_oauth_pending.json")


def _vk_save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(temp, 0o600)
    except OSError:
        pass
    temp.replace(path)


def _vk_load_tokens() -> dict:
    try:
        return json.loads(_vk_token_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def vk_auth_url() -> str:
    """Сгенерировать PKCE-ссылку VK ID и сохранить code_verifier/state."""
    from urllib.parse import urlencode

    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(32)
    _vk_save_json(_vk_pending_path(),
                  {"code_verifier": verifier, "state": state, "created_at": time.time()})
    query = urlencode({
        "response_type": "code",
        "client_id": _vk_client_id(),
        "redirect_uri": VK_ID_REDIRECT_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": VK_ID_SCOPES,
    })
    return f"{VK_ID_AUTH_URL}?{query}"


def parse_vk_redirect(value: str) -> dict:
    """Достать code/state/device_id из redirect-URL (query или payload во фрагменте)."""
    from urllib.parse import parse_qs, unquote, urlsplit

    parts = urlsplit(value.strip())
    found: dict = {}
    for chunk in (parts.query, parts.fragment):
        if chunk:
            for key, vals in parse_qs(chunk).items():
                found.setdefault(key, vals[0])
    payload = found.get("payload")
    if payload:
        data = None
        for attempt in (payload, unquote(payload)):
            try:
                data = json.loads(attempt)
                break
            except ValueError:
                continue
        if data is None:
            try:
                raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
                data = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                data = None
        if isinstance(data, dict):
            for key in ("code", "state", "device_id"):
                if data.get(key):
                    found[key] = str(data[key])
    return {"code": found.get("code"), "state": found.get("state"),
            "device_id": found.get("device_id")}


async def _vk_id_post(form: dict) -> dict:
    import aiohttp

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http:
        async with http.post(VK_ID_TOKEN_URL, data=form) as response:
            text = await response.text()
    try:
        data = json.loads(text)
    except ValueError:
        raise RuntimeError(f"VK ID: неожиданный ответ {text[:300]}")
    if data.get("error"):
        raise RuntimeError(f"VK ID error: {data.get('error')} — {data.get('error_description', '')}")
    if not data.get("access_token"):
        raise RuntimeError(f"VK ID: нет access_token в ответе {text[:300]}")
    return data


def _vk_summary(tokens: dict) -> dict:
    return {key: value for key, value in tokens.items()
            if key not in ("access_token", "refresh_token")}


async def vk_exchange_code(value: str) -> dict:
    """Обменять redirect-URL (code) на access_token + refresh_token."""
    parsed = parse_vk_redirect(value)
    pending_path = _vk_pending_path()
    try:
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RuntimeError("Нет pending-файла авторизации — сначала сгенерируй --vk-auth-url")
    if not parsed.get("code") or not parsed.get("device_id"):
        raise ValueError("В ссылке нет code/device_id")
    if parsed.get("state") != pending.get("state"):
        raise ValueError("state не совпадает с сохранённым")
    data = await _vk_id_post({
        "grant_type": "authorization_code",
        "code": parsed["code"],
        "code_verifier": pending["code_verifier"],
        "redirect_uri": VK_ID_REDIRECT_URI,
        "client_id": _vk_client_id(),
        "device_id": parsed["device_id"],
        "state": pending["state"],
    })
    expires_in = int(data.get("expires_in") or 0)
    tokens = {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token"),
        "expires_at": time.time() + (expires_in or 3600),
        "device_id": parsed["device_id"],
        "user_id": data.get("user_id"),
        "scope": data.get("scope"),
        "updated_at": time.time(),
    }
    _vk_save_json(_vk_token_path(), tokens)
    pending_path.unlink(missing_ok=True)
    return _vk_summary(tokens)


async def vk_refresh_tokens() -> dict:
    """Обновить access_token по refresh_token (ротация: старый refresh становится недействителен)."""
    tokens = _vk_load_tokens()
    if not tokens.get("refresh_token"):
        raise RuntimeError("Нет refresh_token — сначала пройди --vk-auth-url / --vk-auth-code")
    data = await _vk_id_post({
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": _vk_client_id(),
        "device_id": tokens.get("device_id", ""),
        "state": secrets.token_urlsafe(32),
    })
    expires_in = int(data.get("expires_in") or 0)
    new_tokens = {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token") or tokens["refresh_token"],
        "expires_at": time.time() + (expires_in or 3600),
        "device_id": tokens.get("device_id", ""),
        "user_id": data.get("user_id") or tokens.get("user_id"),
        "scope": data.get("scope") or tokens.get("scope"),
        "updated_at": time.time(),
    }
    _vk_save_json(_vk_token_path(), new_tokens)
    return _vk_summary(new_tokens)


async def vk_access_token(settings=None) -> str:
    """Действующий access_token: из файла (с авто-refresh) или env VK_USER_TOKEN."""
    tokens = _vk_load_tokens()
    if tokens.get("access_token"):
        if float(tokens.get("expires_at") or 0) - time.time() > 120:
            return tokens["access_token"]
        if tokens.get("refresh_token"):
            try:
                await vk_refresh_tokens()
                tokens = _vk_load_tokens()
                return tokens["access_token"]
            except Exception as error:  # noqa: BLE001
                logger.warning("VK ID refresh не удался: %s", error)
    return ((getattr(settings, "VK_USER_TOKEN", None) if settings else None)
            or os.getenv("VK_USER_TOKEN") or "").strip()


async def publish_trailer_vk(post_id: int, session_factory, settings) -> dict | None:
    """Загрузить трейлер в VK Видео сообщества и опубликовать запись на стене.

    Требует VK_USER_TOKEN со scope video (ключ пользователя-администратора).
    Возвращает {'video_id', 'owner_id', 'wall_post_id', 'url'} или None.
    """
    import aiohttp

    from bot.db.repositories import Repository
    from bot.services.vk_client import VKClient

    user_token = await vk_access_token(settings)
    group_id = getattr(settings, "VK_GROUP_ID", None) or int(os.getenv("VK_GROUP_ID") or 0)
    if not user_token or not group_id:
        logger.info("VK Video: VK_USER_TOKEN или VK_GROUP_ID не заданы")
        return None

    async with session_factory() as session:
        repo = Repository(session)
        post = await repo.get_channel_post(post_id)
        if not post:
            return None
        payload = json.loads(post.payload or "{}")
        if payload.get("vk_video"):
            return payload["vk_video"]
        report = payload.get("report") or {}
        video_path = Path(report.get("video_path") or "")
        if not video_path.is_file():
            logger.error("VK Video: пост #%s — видео не найдено %s", post_id, video_path)
            return None

    client = VKClient(settings.VK_ACCESS_TOKEN, group_id, user_token=user_token)
    try:
        title = f"{report.get('title') or 'Трейлер'} — трейлер с русскими субтитрами"[:128]
        description = _vk_plain_caption(report)[:5000]
        saved = await client.api_call(
            "video.save",
            {"group_id": group_id, "name": title, "description": description,
             "is_private": 0, "wallpost": 0},
            token=user_token,
        )
        upload_url = saved.get("upload_url")
        video_id = saved.get("video_id")
        owner_id = saved.get("owner_id") or -group_id
        if not upload_url or not video_id:
            raise RuntimeError(f"VK Video: video.save не вернул upload_url/video_id: {saved}")
        logger.info("VK Video: video.save → video_id=%s, загружаю %s (%.1f МБ)",
                    video_id, video_path.name, video_path.stat().st_size / 1e6)

        timeout = aiohttp.ClientTimeout(total=1800)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            form = aiohttp.FormData()
            with video_path.open("rb") as fh:
                form.add_field("video_file", fh, filename="trailer.mp4", content_type="video/mp4")
                async with http.post(upload_url, data=form) as response:
                    text = await response.text()
                    if response.status != 200:
                        raise RuntimeError(f"VK Video upload HTTP {response.status}: {text[:300]}")
        try:
            uploaded = json.loads(text)
        except ValueError:
            raise RuntimeError(f"VK Video upload: неожиданный ответ: {text[:300]}")
        if "error" in uploaded:
            raise RuntimeError(f"VK Video upload error: {uploaded['error']}")
        uploaded_video_id = uploaded.get("video_id") or video_id
        uploaded_owner_id = uploaded.get("owner_id") or owner_id
        logger.info("VK Video: файл загружен (video_id=%s, owner_id=%s)",
                    uploaded_video_id, uploaded_owner_id)

        wall_post_id = None
        try:
            wall_post_id = await client.post_to_wall(
                _vk_plain_caption(report),
                attachments=[f"video{uploaded_owner_id}_{uploaded_video_id}"],
            )
            logger.info("VK Video: запись на стене опубликована (post_id=%s)", wall_post_id)
        except Exception as error:  # noqa: BLE001 — видео уже загружено
            logger.warning("VK Video: запись на стене не удалась: %s", error)

        result = {"video_id": int(uploaded_video_id), "owner_id": int(uploaded_owner_id),
                  "wall_post_id": wall_post_id,
                  "url": f"https://vk.com/video{uploaded_owner_id}_{uploaded_video_id}"}
        async with session_factory() as session:
            repo = Repository(session)
            again = await repo.get_channel_post(post_id)
            data = json.loads(again.payload or "{}")
            data["vk_video"] = result
            again.payload = json.dumps(data, ensure_ascii=False)
            await session.commit()
        return result
    finally:
        await client.close()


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
            # Короткий тизер/битый ролик не должен пересканироваться каждый час;
            # сразу закрываем и выбранный трейлер, и остальные версии этого тайтла.
            failed = [trailer["key"], *(item.get("sibling_keys") or [])]
            seen.update(failed)
            journal.remember_skipped(failed)
            continue
        journal.record(report)
        seen.add(trailer["key"])
        siblings = [key for key in item.get("sibling_keys") or [] if key not in seen]
        seen.update(siblings)
        journal.remember_skipped(siblings)
        video_path = Path(report["video"])
        if not video_path.is_absolute():
            video_path = (ROOT / video_path).resolve()
        report["video_path"] = str(video_path)
        report["caption_hook"] = await asyncio.to_thread(trailer_hook, report)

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


def telegram_video_path(video_path: Path) -> Path:
    """Путь к видео, которое Bot API сможет принять (≤49 МБ).

    Если ролик больше лимита, дожимает его в соседний `-telegram.mp4`
    (тот же файл потом используется и для публикации в канал). Если после
    первого сжатия размер всё ещё выше лимита — пробуем более сильные степени.
    """
    max_bytes = 47 * 1024 * 1024
    if video_path.stat().st_size <= max_bytes:
        return video_path
    small = video_path.with_name(video_path.stem + "-telegram.mp4")
    if small.is_file() and small.stat().st_size <= max_bytes:
        return small
    from bot.services.trailer_subtitles import encoder

    attempts = (("23", None), ("28", None), ("32", None),
                ("30", "scale=-2:720"), ("32", "scale=-2:540"))
    if small.is_file():  # уже пробовали crf 23 — он не уложился в лимит
        attempts = attempts[1:]
    for crf, video_filter in attempts:
        args = [encoder(), "-nostdin", "-loglevel", "error", "-y", "-i", str(video_path),
                "-c:v", "libx264", "-preset", "fast", "-crf", crf]
        if video_filter:
            args += ["-vf", video_filter]
        args += ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                 "-movflags", "+faststart", str(small)]
        subprocess.run(args, check=True, timeout=900)
        if small.is_file() and small.stat().st_size <= max_bytes:
            return small
    raise RuntimeError(
        f"Не удалось ужать видео {video_path.name} до лимита Bot API ({max_bytes} байт)")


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
    send_path = telegram_video_path(video_path)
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
    try:
        vk = await publish_trailer_vk(post_id, session_factory, settings)
        if vk:
            logger.info("Trailer post #%s: VK Video %s", post_id, vk.get("url"))
    except Exception as error:  # noqa: BLE001 — Telegram уже опубликован
        logger.warning("Trailer post #%s: VK Video не опубликован: %s", post_id, error)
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
    parser.add_argument("--vk-post-id", type=int, default=None,
                        help="загрузить трейлер существующего поста в VK Video")
    parser.add_argument("--vk-auth-url", action="store_true",
                        help="сгенерировать PKCE-ссылку VK ID для авторизации")
    parser.add_argument("--vk-auth-code", default=None,
                        help="обменять redirect-URL после входа VK ID на токены")
    parser.add_argument("--vk-refresh", action="store_true",
                        help="принудительно обновить VK ID access_token по refresh_token")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.vk_auth_url:
        print(vk_auth_url(), flush=True)
        return
    if args.vk_auth_code is not None:
        summary = asyncio.run(vk_exchange_code(args.vk_auth_code))
        print("VK ID tokens saved: " + json.dumps(summary, ensure_ascii=False), flush=True)
        return
    if args.vk_refresh:
        summary = asyncio.run(vk_refresh_tokens())
        print("VK ID refreshed: " + json.dumps(summary, ensure_ascii=False), flush=True)
        return
    if args.vk_post_id is not None:
        from bot.config import Settings
        from bot.db.engine import create_db_engine, get_session_factory

        async def _run_vk():
            settings = Settings.from_env()
            engine = create_db_engine(settings.DATABASE_URL)
            try:
                result = await publish_trailer_vk(args.vk_post_id, get_session_factory(engine), settings)
                print(f"vk #{args.vk_post_id}: {result}", flush=True)
            finally:
                await engine.dispose()

        asyncio.run(_run_vk())
        return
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
